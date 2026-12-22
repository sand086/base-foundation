import os
import base64
import logging
import logging.config
import uuid
import html
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from io import BytesIO
import sys

import zeep
from zeep.plugins import HistoryPlugin
from lxml import etree
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session
from pydantic import BaseModel, ValidationError
from typing import List, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_der_private_key
from cryptography.hazmat.backends import default_backend

import qrcode
from jinja2 import Environment, FileSystemLoader
from weasyprint import HTML
from app.integrations.sat.retry_queue import register_sat_retry
from app.integrations.sat.soap_client import create_pac_client, is_pac_timeout_error

try:
    from num2words import num2words

    HAS_NUM2WORDS = True
    print("✅ [OK] NUM2WORDS ENCONTRADO EN:", sys.executable)
except ImportError as e:
    HAS_NUM2WORDS = False
    print("❌ [ERROR CRÍTICO] NO ENCONTRÉ NUM2WORDS.")

from app.db.database import get_db
from app.modules.logistics.schemas import ReceivableInvoiceCreate
from app.models.models import (
    Trip,
    TripLeg,
    ReceivableInvoice,
    Client as ClientModel,
    Unit,
    Operator,
    SystemConfig,
    SatLocationCode,
    SatProduct,
    SatServiceType,
    SatRetryQueue,
    ReceivableInvoicePayment,
    ReceivableInvoiceDocumentHistory,
    ReceivablePaymentDocumentHistory,
    BankAccount,
)
from app.modules.finance import crud as finance_crud
from app.modules.finance import schemas as finance_schemas
from app.modules.auth.router import get_current_active_user
from app.core.security import verify_password

router = APIRouter()

logging.config.dictConfig(
    {
        "version": 1,
        "formatters": {
            "verbose": {
                "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
            }
        },
        "handlers": {
            "console": {"class": "logging.StreamHandler", "formatter": "verbose"}
        },
        "loggers": {
            "zeep.transports": {"level": "DEBUG", "handlers": ["console"]},
            "billing.audit": {"level": "DEBUG", "handlers": ["console"]},
        },
    }
)
logger = logging.getLogger("billing.audit")

DEFAULT_LEYENDA = "Condiciones de prestación de servicios que ampara la CARTA DE PORTE O COMPROBANTE PARA EL TRANSPORTE DE MERCANCÍAS. PRIMERA.- Para los efectos del presente contrato..."

# =========================================================
#  MAPEO INTELIGENTE DE ESTADOS SAT (INEGI -> 3 LETRAS)
# =========================================================
SAT_ESTADOS_MAP = {
    "01": "AGU",
    "1": "AGU",
    "02": "BCN",
    "2": "BCN",
    "03": "BCS",
    "3": "BCS",
    "04": "CAM",
    "4": "CAM",
    "05": "COA",
    "5": "COA",
    "06": "COL",
    "6": "COL",
    "07": "CHP",
    "7": "CHP",
    "08": "CHH",
    "8": "CHH",
    "09": "CMX",
    "9": "CMX",
    "10": "DUR",
    "11": "GUA",
    "12": "GRO",
    "13": "HID",
    "14": "JAL",
    "15": "MEX",
    "16": "MIC",
    "17": "MOR",
    "18": "NAY",
    "19": "NLE",
    "20": "OAX",
    "21": "PUE",
    "22": "QUE",
    "23": "ROO",
    "24": "SLP",
    "25": "SIN",
    "26": "SON",
    "27": "TAB",
    "28": "TAM",
    "29": "TLA",
    "30": "VER",
    "31": "YUC",
    "32": "ZAC",
    "DIF": "CMX",
    "CDMX": "CMX",
}


def normalizar_estado_sat(estado: str) -> str:
    if not estado:
        return ""
    estado_str = str(estado).strip().upper()
    if len(estado_str) == 3 and estado_str in SAT_ESTADOS_MAP.values():
        return estado_str
    return SAT_ESTADOS_MAP.get(estado_str, estado_str)


def xml_clean(val: any) -> str:
    if val is None:
        return ""
    return html.escape(
        str(val)
        .replace("\n", " ")
        .replace("\r", "")
        .replace(" | ", " - ")
        .replace("|", "-")
        .strip(),
        quote=True,
    )


def _clean_float(val) -> float:
    if val is None:
        return 0.0
    try:
        if isinstance(val, str):
            val = val.replace(",", "").strip()
            if not val:
                return 0.0
        return float(val)
    except (ValueError, TypeError):
        return 0.0


def formatear_importe_letra(total_float: float, moneda: str = "MXN") -> str:
    moneda_clean = str(moneda or "MXN").strip().upper()
    if "." in moneda_clean:
        moneda_clean = moneda_clean.split(".")[-1]

    catalogo_monedas = {
        "MXN": ("PESO", "PESOS", "MXN"),
        "USD": ("DÓLAR", "DÓLARES", "USD"),
        "EUR": ("EURO", "EUROS", "EUR"),
    }
    singular, plural, sufijo = catalogo_monedas.get(
        moneda_clean, (moneda_clean, moneda_clean, moneda_clean)
    )

    if HAS_NUM2WORDS:
        entero = int(total_float)
        decimales = int(round((total_float - entero) * 100))
        texto = num2words(entero, lang="es").upper()
        if texto == "UNO":
            texto = "UN"
        etiqueta = singular if entero == 1 else plural
        return f"({texto} {etiqueta} {decimales:02d}/100 {sufijo})"

    return f"({total_float:,.2f} {sufijo})"


def get_sat_trailer_code(tipo: str) -> str:
    if not tipo:
        return "CTR004"
    tipo_upper = str(tipo).strip().upper()
    if re.match(r"^CTR0[0-9]{2}$", tipo_upper):
        return tipo_upper
    tipo_lower = tipo_upper.lower()

    if "caballete" in tipo_lower:
        return "CTR001"
    if "abierta" in tipo_lower and "caja" in tipo_lower:
        return "CTR003"
    if "cerrada" in tipo_lower and "caja" in tipo_lower:
        return "CTR004"
    if "recolecci" in tipo_lower or "frontal" in tipo_lower:
        return "CTR005"
    if "refrigerada" in tipo_lower and "caja" in tipo_lower:
        return "CTR006"
    if "seca" in tipo_lower and "caja" in tipo_lower:
        return "CTR007"
    if "transferencia" in tipo_lower:
        return "CTR008"
    if "cama baja" in tipo_lower or "ganso" in tipo_lower:
        return "CTR009"
    if (
        "portacontenedor" in tipo_lower
        or "chasis" in tipo_lower
        or "dolly" in tipo_lower
    ):
        return "CTR010"
    if "plataforma" in tipo_lower:
        return "CTR021"
    if "caja" in tipo_lower:
        return "CTR002"
    return "CTR004"


class BillingService:
    def __init__(self, db: Session):
        self.db = db
        self.env = os.getenv("ENVIRONMENT", "PROD").upper()
        self.suffix = "_qa" if self.env == "QA" else ""
        logger.info(f"INICIALIZANDO BILLING SERVICE (FACTURACIÓN) EN MODO: {self.env}")

        if self.env == "QA":
            self.wsdl_timbrado = os.getenv(
                "PAC_WSDL_QA",
                "https://testing.solucionfactible.com/ws/services/Timbrado?wsdl",
            )
            self.pac_user = os.getenv("PAC_USER_QA", "testing@solucionfactible.com")
            self.pac_pass = os.getenv("PAC_PASS_QA", "timbrado.SF.16672")
        else:
            self.wsdl_timbrado = os.getenv(
                "PAC_WSDL_PROD",
                "https://solucionfactible.com/ws/services/Timbrado?wsdl",
            )
            self.pac_user = os.getenv("PAC_USER_PROD", "TU_USUARIO_PROD")
            self.pac_pass = os.getenv("PAC_PASS_PROD", "TU_PASS_PROD")

        self.history = HistoryPlugin()
        self.base_path = Path(
            os.getenv("APP_BASE_PATH", Path(__file__).resolve().parents[2])
        )
        self.cert_dir = Path(os.getenv("CERT_DIR", self.base_path / "certs"))
        self.storage_dir = Path(
            os.getenv("STORAGE_DIR", self.base_path / "storage" / "xml_timbrados")
        )
        self.templates_dir = Path(
            os.getenv("TEMPLATES_DIR", self.base_path / "templates")
        )

        self.cert_dir.mkdir(parents=True, exist_ok=True)
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        cert_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"sat_cert_path{self.suffix}")
            .first()
        )
        key_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"sat_key_path{self.suffix}")
            .first()
        )
        pass_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"sat_key_password{self.suffix}")
            .first()
        )

        self.path_cer = (
            Path(cert_conf.value)
            if cert_conf and cert_conf.value
            else (self.cert_dir / "default.cer")
        )
        self.path_key = (
            Path(key_conf.value)
            if key_conf and key_conf.value
            else (self.cert_dir / "default.key")
        )
        self.key_password = pass_conf.value if pass_conf else "12345678a"

        rfc_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"empresa_rfc{self.suffix}")
            .first()
        )
        leyenda_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"sat_leyenda_legal{self.suffix}")
            .first()
        )
        raw_leyenda = (
            leyenda_conf.value
            if leyenda_conf and leyenda_conf.value
            else DEFAULT_LEYENDA
        )

        if 'Comentario="' in raw_leyenda:
            texto = raw_leyenda.split('Comentario="', 1)[1]
        elif "Comentario='" in raw_leyenda:
            texto = raw_leyenda.split("Comentario='", 1)[1]
        else:
            texto = raw_leyenda

        texto = re.sub(r'["\']?\s*></.*?>(.*)$', "", texto, flags=re.IGNORECASE)
        texto = re.sub(r'["\']?\s*/?>\s*$', "", texto)
        self.leyenda_legal_db = texto.strip()

        nombre_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"empresa_nombre{self.suffix}")
            .first()
        )
        regimen_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"empresa_regimen_fiscal{self.suffix}")
            .first()
        )
        cp_conf = (
            self.db.query(SystemConfig)
            .filter_by(key=f"empresa_cp{self.suffix}")
            .first()
        )

        self.emisor_rfc = (
            rfc_conf.value if rfc_conf and rfc_conf.value else "EKU9003173C9"
        )
        raw_emisor = (
            nombre_conf.value if nombre_conf and nombre_conf.value else "RAPIDOS 3T"
        )
        raw_emisor = (
            raw_emisor.upper()
            .replace(" S.A. DE C.V.", "")
            .replace(" SA DE CV", "")
            .strip()
        )

        self.emisor_nombre = (
            "RAPIDOS 3T" if self.emisor_rfc == "EKU9003173C9" else raw_emisor
        )
        self.emisor_regimen = (
            regimen_conf.value if regimen_conf and regimen_conf.value else "624"
        )
        self.emisor_cp = str(cp_conf.value).strip() if cp_conf and cp_conf.value else ""

        loc_emisor = (
            self.db.query(SatLocationCode)
            .filter(SatLocationCode.codigo_postal == self.emisor_cp)
            .first()
        )
        if loc_emisor:
            self.emisor_estado = normalizar_estado_sat(loc_emisor.estado_clave)
            self.emisor_municipio = str(loc_emisor.municipio_clave).zfill(3)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"ERROR INTERNO: El CP de tu empresa (Emisor) '{self.emisor_cp}' está vacío o no existe en tu tabla.",
            )

    def _generar_sello_xslt(self, xml_bytes: bytes) -> tuple[str, str]:
        xslt_path = (
            Path(__file__).parent
            / "cadenas_sat_originales_base"
            / "cadenaoriginal_4_0.xslt.xml"
        )
        if not xslt_path.exists():
            raise HTTPException(
                status_code=500, detail=f"XSLT no encontrado en {xslt_path}"
            )
        try:
            parser = etree.XMLParser(
                load_dtd=False, no_network=True, resolve_entities=False
            )
            xslt_doc = etree.parse(str(xslt_path), parser=parser)
            transform = etree.XSLT(xslt_doc)
            xml_doc = etree.fromstring(xml_bytes, parser=parser)
            cadena_original_tree = transform(xml_doc)
            cadena_original = (
                str(cadena_original_tree)
                .replace('<?xml version="1.0" encoding="UTF-8"?>', "")
                .replace("\n", "")
                .strip()
            )

            with open(self.path_key, "rb") as f:
                private_key = load_der_private_key(
                    f.read(), password=self.key_password.encode()
                )

            signature = private_key.sign(
                cadena_original.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256()
            )
            sello_b64 = base64.b64encode(signature).decode("utf-8")
            return sello_b64, cadena_original
        except Exception as e:
            logger.error(f"Fallo en motor criptográfico blindado: {e}")
            raise HTTPException(status_code=500, detail=f"Error en Sello SAT: {str(e)}")

    def _get_y_avanzar_folio(self, serie: str) -> int:
        from app.models.models import SystemConfig, ReceivableInvoice
        from sqlalchemy.orm import (
            noload,
        )  # <-- IMPORTANTE: Remueve el LEFT JOIN de auditoría

        config_key = f"folio_actual_{serie}"
        secuencia = (
            self.db.query(SystemConfig)
            .filter(SystemConfig.key == config_key)
            .options(
                noload("*")
            )  # <-- FIX: Permite el bloqueo FOR UPDATE en PostgreSQL
            .with_for_update()
            .first()
        )

        if not secuencia:
            ult_folio = 0
            registros = (
                self.db.query(ReceivableInvoice.folio_interno)
                .filter(ReceivableInvoice.folio_interno.like(f"{serie}-%"))
                .all()
            )
            for (f_int,) in registros:
                if f_int and "-" in f_int:
                    try:
                        num = int(f_int.split("-")[1])
                        if num > ult_folio:
                            ult_folio = num
                    except ValueError:
                        pass

            nuevo_folio = ult_folio + 1
            secuencia = SystemConfig(
                key=config_key, value=str(nuevo_folio), grupo="folios", tipo="integer"
            )
            self.db.add(secuencia)
        else:
            nuevo_folio = int(secuencia.value) + 1
            secuencia.value = str(nuevo_folio)

        self.db.flush()
        return nuevo_folio

    def _guardar_xml_disco(self, xml_bytes: bytes, uuid: str):
        with open(self.storage_dir / f"{uuid}.xml", "wb") as f:
            f.write(xml_bytes)

    def _marcar_timbrado_pendiente(
        self,
        factura: ReceivableInvoice,
        error: Exception,
        payload: dict | None = None,
        relacion_uuid: str | None = None,
    ):
        factura.status_sat = "PENDIENTE_TIMBRADO"
        factura.detalle_sat = (
            "Timeout esperando respuesta del PAC. El CFDI puede haber sido recibido; "
            "requiere conciliación/reintento antes de generar otro timbre."
        )
        register_sat_retry(
            self.db,
            invoice=factura,
            operation_type="timbrado",
            source_service=self.__class__.__name__,
            error=error,
            payload={
                "sat_payload": payload or {},
                "relacion_uuid": relacion_uuid,
                "invoice_id": factura.id,
                "viaje_id": factura.viaje_id,
                "folio_interno": factura.folio_interno,
                "is_nominal": factura.is_nominal,
                "status_sat": factura.status_sat,
            },
            http_status=202,
        )
        self.db.commit()
        logger.warning(
            "Timbrado pendiente por timeout. factura_id=%s folio=%s error=%s",
            getattr(factura, "id", None),
            getattr(factura, "folio_interno", None),
            error,
        )

    def regenerar_todos_los_pdfs(self):
        from app.models.models import ReceivableInvoice

        facturas = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.uuid.isnot(None))
            .all()
        )
        exitos = 0
        errores = []
        for fac in facturas:
            try:
                self.regenerar_pdf_factura(fac.id)
                exitos += 1
            except Exception as e:
                errores.append(f"{fac.folio_interno}: {str(e)}")
        return {"status": "success", "reconstruidos": exitos, "errores": errores}

    def regenerar_pdf_factura(self, invoice_id: int):
        """
        Lee el XML oficial del disco duro y reconstruye el PDF garantizando
        que los datos sean 100% idénticos a los sellados por el SAT.
        """
        from app.models.models import ReceivableInvoice
        from lxml import etree
        import qrcode
        from io import BytesIO

        factura = self.db.query(ReceivableInvoice).filter(ReceivableInvoice.id == invoice_id).first()
        if not factura or not factura.uuid:
            raise ValueError(f"Factura ID {invoice_id} no encontrada o sin UUID timbrado.")

        # 1. Buscar XML en el servidor
        xml_path_upper = self.storage_dir / f"{factura.uuid.upper()}.xml"
        xml_path_lower = self.storage_dir / f"{factura.uuid.lower()}.xml"
        xml_path = xml_path_upper if xml_path_upper.exists() else xml_path_lower

        if not xml_path.exists():
            raise ValueError(f"No se encontró el XML físico en: {xml_path}")

        with open(xml_path, "rb") as f:
            cfdi_bytes = f.read()

        # 2. Parsear el XML
        root = etree.fromstring(cfdi_bytes)
        ns = {
            "cfdi": "http://www.sat.gob.mx/cfd/4",
            "tfd": "http://www.sat.gob.mx/TimbreFiscalDigital",
            "cartaporte31": "http://www.sat.gob.mx/CartaPorte31"
        }

        tfd_nodes = root.xpath("//tfd:TimbreFiscalDigital", namespaces=ns)
        if not tfd_nodes:
            raise ValueError("El XML no contiene el nodo de TimbreFiscalDigital")
        
        tfd_node = tfd_nodes[0]
        s_sat = tfd_node.get("SelloSAT", "")
        c_sat = tfd_node.get("NoCertificadoSAT", "")
        s_emi = root.xpath("//cfdi:Comprobante/@Sello", namespaces=ns)[0]
        fecha_timbrado = tfd_node.get("FechaTimbrado")
        
        cadena_original_tfd = f"||{tfd_node.get('Version', '1.1')}|{factura.uuid}|{fecha_timbrado}|{tfd_node.get('RfcProvCertif')}|{tfd_node.get('SelloCFD')}|{c_sat}||"

        total_float = float(root.get("Total", 0))
        moneda_xml = root.get("Moneda", "MXN")
        importe_letra = formatear_importe_letra(total_float, moneda_xml)

        # 3. Extraer info para el Código QR
        rfc_emisor = root.xpath("//cfdi:Emisor/@Rfc", namespaces=ns)[0]
        rfc_receptor = root.xpath("//cfdi:Receptor/@Rfc", namespaces=ns)[0]
        
        qr_string = f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx?id={factura.uuid}&re={rfc_emisor}&rr={rfc_receptor}&tt={total_float:.2f}&fe={s_emi[-8:]}"
        qr = qrcode.QRCode(version=1, box_size=10, border=2)
        qr.add_data(qr_string)
        qr.make(fit=True)
        buffer = BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buffer, format="PNG")

        # 4. Extraer los conceptos directo del XML
        conceptos_render = []
        for c in root.xpath("//cfdi:Conceptos/cfdi:Concepto", namespaces=ns):
            conceptos_render.append({
                "clave": c.get("ClaveProdServ"),
                "cantidad": c.get("Cantidad"),
                "unidad": c.get("ClaveUnidad"),
                "descripcion": c.get("Descripcion"),
                "precio": float(c.get("ValorUnitario")),
                "importe": float(c.get("Importe")),
            })

        subtotal = float(root.get("SubTotal", 0))
        impuestos_node = root.xpath("//cfdi:Comprobante/cfdi:Impuestos", namespaces=ns)
        iva = float(impuestos_node[0].get("TotalImpuestosTrasladados", 0)) if impuestos_node and impuestos_node[0].get("TotalImpuestosTrasladados") else 0.0
        retenciones = float(impuestos_node[0].get("TotalImpuestosRetenidos", 0)) if impuestos_node and impuestos_node[0].get("TotalImpuestosRetenidos") else 0.0

        # 5. Armar el diccionario para la plantilla PDF
        viaje = factura.trip
        cliente_db = factura.client
        subcliente_db = factura.sub_client or (viaje.sub_client if viaje else None)

        raw_ref = " ".join(str(getattr(viaje, "referencia", "") or "").split()) if viaje else ""
        if raw_ref.upper() in ["S/R", "N/A", "NONE", "NULL"]:
            raw_ref = ""
        booking_ref = (
            " ".join(str(getattr(viaje, "booking_referencia", "") or "").split())
            if viaje
            else ""
        )
        ref_rebuild = raw_ref or booking_ref or "S/R"

        # Extraer datos de Carta Porte del XML si existen
        cp_node = root.xpath("//cartaporte31:CartaPorte", namespaces=ns)
        cp_extra = {}
        if cp_node:
            cp = cp_node[0]
            merc_nodes = root.xpath("//cartaporte31:Mercancias", namespaces=ns)
            merc_item = root.xpath("//cartaporte31:Mercancia", namespaces=ns)
            auto_nodes = root.xpath("//cartaporte31:Autotransporte", namespaces=ns)
            veh_nodes = root.xpath("//cartaporte31:IdentificacionVehicular", namespaces=ns)
            seg_nodes = root.xpath("//cartaporte31:Seguros", namespaces=ns)
            rem_nodes = root.xpath("//cartaporte31:Remolque", namespaces=ns)
            op_nodes = root.xpath("//cartaporte31:TiposFigura", namespaces=ns)

            cp_extra = {
                "id_ccp": cp.get("IdCCP", ""),
                "distancia_total": cp.get("TotalDistRec", 0),
                "peso_bruto": merc_nodes[0].get("PesoBrutoTotal", 0) if merc_nodes else 0,
                "bienes_transp": merc_item[0].get("BienesTransp", "") if merc_item else "",
                "cantidad": merc_item[0].get("Cantidad", "1") if merc_item else "1",
                "descripcion_mercancia_pdf": (
                    viaje.descripcion_mercancia.split("|")[-1].strip()
                    if viaje and viaje.descripcion_mercancia
                    else (merc_item[0].get("Descripcion", "") if merc_item else "")
                ),
                "es_material_peligroso": (
                    (merc_item[0].get("MaterialPeligroso", "No").lower() in ["sí", "si"])
                    if merc_item
                    else False
                ),
                "cve_material_peligroso": merc_item[0].get("CveMaterialPeligroso", "") if merc_item else "",
                "embalaje": merc_item[0].get("Embalaje", "") if merc_item else "",
                "permiso_sct": auto_nodes[0].get("PermSCT", "") if auto_nodes else "",
                "num_permiso": auto_nodes[0].get("NumPermisoSCT", "") if auto_nodes else "",
                "config_vehicular": veh_nodes[0].get("ConfigVehicular", "") if veh_nodes else "",
                "placas": veh_nodes[0].get("PlacaVM", "") if veh_nodes else "",
                "anio_modelo": veh_nodes[0].get("AnioModeloVM", "") if veh_nodes else "",
                "aseguradora": seg_nodes[0].get("AseguraRespCivil", "") if seg_nodes else "",
                "poliza": seg_nodes[0].get("PolizaRespCivil", "") if seg_nodes else "",
                "subtipo_remolque": rem_nodes[0].get("SubTipoRem", "") if len(rem_nodes) > 0 else "",
                "placa_remolque_1": rem_nodes[0].get("Placa", "") if len(rem_nodes) > 0 else "",
                "subtipo_remolque_2": rem_nodes[1].get("SubTipoRem", "") if len(rem_nodes) > 1 else "",
                "placa_remolque_2": rem_nodes[1].get("Placa", "") if len(rem_nodes) > 1 else "",
                "rfc_operador": op_nodes[0].get("RFCFigura", "") if op_nodes else "",
                "nombre_operador": op_nodes[0].get("NombreFigura", "") if op_nodes else "",
                "licencia": op_nodes[0].get("NumLicencia", "") if op_nodes else "",
            }

        # 5. Armar el diccionario para la plantilla PDF
        d = {
            **cp_extra,
            "serie": root.get("Serie", ""),
            "folio": root.get("Folio", ""),
            "folio_interno": factura.folio_interno,
            "fecha": root.get("Fecha"),
            "fecha_sat_con_hora": fecha_timbrado,
            "subtotal": subtotal,
            "iva": iva,
            "retenciones": retenciones,
            "total": total_float,
            "forma_pago": root.get("FormaPago", "99"),
            "metodo_pago": root.get("MetodoPago", "PPD"),
            "moneda": root.get("Moneda", "MXN"),
            "tc": root.get("TipoCambio", "1"),
            "rfc_cliente": rfc_receptor,
            "nombre_cliente": root.xpath("//cfdi:Receptor/@Nombre", namespaces=ns)[0],
            "cp_cliente": root.xpath("//cfdi:Receptor/@DomicilioFiscalReceptor", namespaces=ns)[0],
            "direccion_cliente": getattr(cliente_db, "direccion_fiscal", "") or "",
            "regimen_cliente": root.xpath("//cfdi:Receptor/@RegimenFiscalReceptor", namespaces=ns)[0],
            "uso_cfdi": root.xpath("//cfdi:Receptor/@UsoCFDI", namespaces=ns)[0],
            "conceptos": conceptos_render,
            "leyenda_legal": self.leyenda_legal_db,
            "referencia_cliente": ref_rebuild,
            "contenedor_1": getattr(viaje, "contenedor_1", "") if viaje else "",
            "contenedor_2": getattr(viaje, "contenedor_2", "") if viaje else "",
            "tipo_operacion": (
                str(getattr(viaje, "tipo_operacion", "nacional") or "nacional").lower()
                if viaje
                else "nacional"
            ),
            "booking_referencia": booking_ref,
            "pedimento": (getattr(viaje, "pedimento", "") or "") if viaje else "",
            "subcliente_nombre": getattr(subcliente_db, "nombre", "") if subcliente_db else "",
            "subcliente_telefono": getattr(subcliente_db, "telefono", "") if subcliente_db else "",
            "subcliente_correo": (
                getattr(subcliente_db, "correo_electronico", getattr(subcliente_db, "correo", ""))
                if subcliente_db
                else ""
            ),
            "subcliente_direccion": (
                getattr(subcliente_db, "direccion", "")
                if subcliente_db
                else (getattr(viaje, "destination", "") if viaje else "")
            ),
        }

        # 6. Llamar al motor de diseño para crear el archivo .pdf
        self._generar_pdf_con_diseno(
            d,
            factura.uuid,
            buffer.getvalue(),
            s_sat,
            s_emi,
            c_sat,
            cadena_original_tfd,
            importe_letra
        )

        return {"status": "success", "message": f"PDF reconstruido exitosamente para {factura.folio_interno}"}


    def _obtener_datos_completos(
        self, viaje_id: int, buscar_tramo_carretera: bool = False
    ):
        viaje = self.db.query(Trip).filter(Trip.id == viaje_id).first()
        if not viaje:
            raise HTTPException(status_code=404, detail="Viaje no encontrado.")

        cliente = (
            self.db.query(ClientModel).filter(ClientModel.id == viaje.client_id).first()
        )
        if not viaje.legs:
            raise HTTPException(
                status_code=400, detail="El viaje no tiene tramos (TripLeg)."
            )

        tramo_seleccionado = viaje.legs[0]
        if buscar_tramo_carretera and len(viaje.legs) > 1:
            tramo_ruta = next(
                (leg for leg in viaje.legs if "ruta" in str(leg.leg_type).lower()), None
            )
            tramo_seleccionado = tramo_ruta if tramo_ruta else viaje.legs[-1]

        unidad = (
            self.db.query(Unit).filter(Unit.id == tramo_seleccionado.unit_id).first()
        )
        operador = (
            self.db.query(Operator)
            .filter(Operator.id == tramo_seleccionado.operator_id)
            .first()
        )
        r1 = (
            self.db.query(Unit).filter(Unit.id == viaje.remolque_1_id).first()
            if viaje.remolque_1_id
            else None
        )
        r2 = (
            self.db.query(Unit).filter(Unit.id == viaje.remolque_2_id).first()
            if viaje.remolque_2_id
            else None
        )

        return viaje, cliente, unidad, operador, r1, r2

    def _resolver_concepto_sat_y_referencia(
        self,
        viaje,
        is_nominal: bool = False,
        clave_override: Optional[str] = None,
        descripcion_override: Optional[str] = None,
    ) -> tuple[str, str, str]:
        clave_servicio = str(
            clave_override
            or getattr(viaje, "sat_clave_servicio", "")
            or "78101802"
        ).strip()

        raw_ref = " ".join(str(getattr(viaje, "referencia", "") or "").split())
        if raw_ref.upper() in ["S/R", "N/A", "NONE", "NULL"]:
            raw_ref = ""
        ref_efectiva = raw_ref or " ".join(
            str(getattr(viaje, "booking_referencia", "") or "").split()
        )

        if is_nominal:
            desc_base = "FLETE NOMINAL"
        else:
            desc_limpia_override = " ".join(str(descripcion_override or "").split())
            if desc_limpia_override and desc_limpia_override.upper() not in [
                "FLETE DE CARGA GENERAL",
                "FLETE CARGA GENERAL",
                "SERVICIO",
                "FACTURA LIBRE",
            ]:
                desc_base = desc_limpia_override
            else:
                registro_srv = (
                    self.db.query(SatServiceType)
                    .filter(
                        SatServiceType.clave == clave_servicio,
                        SatServiceType.activo == True,
                    )
                    .first()
                )
                registro_prod = (
                    None
                    if registro_srv
                    else self.db.query(SatProduct)
                    .filter(
                        SatProduct.clave == clave_servicio,
                        SatProduct.activo == True,
                    )
                    .first()
                )

                if registro_srv and getattr(registro_srv, "descripcion", "").strip():
                    desc_base = registro_srv.descripcion.strip().upper()
                elif registro_prod and getattr(registro_prod, "descripcion", "").strip():
                    desc_base = registro_prod.descripcion.strip().upper()
                else:
                    desc_base = "FLETE DE CARGA GENERAL"

        if not is_nominal and ref_efectiva and ref_efectiva.upper() not in desc_base.upper():
            desc_final = f"{desc_base} - REF: {ref_efectiva}"
        else:
            desc_final = desc_base

        return clave_servicio, desc_final, (ref_efectiva or "S/R")

   
    def _build_dict_from_models(
        self,
        viaje,
        cliente,
        unidad,
        operador,
        r1,
        r2,
        is_nominal=False,
        ocultar_montos=False,
        serie_forzada=None,
        folio_forzado=None,
        clave_servicio_override=None,
        descripcion_concepto_override=None,
        exclude_invoice_id=None,
    ) -> dict:
        tarifa = viaje.tariff

        if tarifa and not is_nominal:
            subtotal = float(tarifa.tarifa_base or 0.0)
            iva_pct = float(tarifa.iva_porcentaje or 16.0) / 100.0
            ret_pct = float(tarifa.retencion_porcentaje or 4.0) / 100.0
            dist_km = int(tarifa.distancia_km or 100)
            distancia_real = dist_km
        else:
            subtotal = 1.00 if is_nominal else float(viaje.tarifa_base or 0.0)
            iva_pct = 0.16
            ret_pct = 0.04
            distancia_real = 100 if is_nominal else 450

        iva = subtotal * iva_pct
        retenciones = subtotal * ret_pct
        total = subtotal + iva - retenciones

        subcliente = viaje.sub_client
        cp_destino_fisico = (
            str(getattr(subcliente, "codigo_postal", "")).strip() if subcliente else ""
        )
        if not cp_destino_fisico:
            cp_destino_fisico = (
                str(getattr(cliente, "codigo_postal_fiscal", "")).strip()
                if cliente
                else ""
            )

        loc_destino = (
            self.db.query(SatLocationCode)
            .filter(SatLocationCode.codigo_postal == cp_destino_fisico)
            .first()
        )
        if loc_destino:
            estado_dest = normalizar_estado_sat(loc_destino.estado_clave)
            municipio_dest = str(loc_destino.municipio_clave).zfill(3)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Error Carta Porte: El código postal de destino '{cp_destino_fisico}' NO existe en los catálogos del SAT.",
            )

        clave_mercancia_final = (
            getattr(viaje, "sat_clave_producto", "01010101") or "01010101"
        )
        producto_sat = (
            self.db.query(SatProduct)
            .filter(SatProduct.clave == clave_mercancia_final)
            .first()
        )
        catalogo_peligroso = (
            str(producto_sat.es_material_peligroso).strip() if producto_sat else "0,1"
        )

        usuario_marco_peligroso = getattr(viaje, "es_material_peligroso", False)
        if catalogo_peligroso == "0":
            es_peligroso_final = False
        elif catalogo_peligroso == "1":
            es_peligroso_final = True
        else:
            es_peligroso_final = usuario_marco_peligroso

        raw_cve = str(getattr(viaje, "cve_material_peligroso", "") or "")
        cve_limpia = raw_cve.upper().replace("UN", "").strip()

        serie_final = serie_forzada or "CP"
        folio_final = (
            folio_forzado if folio_forzado else self._get_y_avanzar_folio(serie_final)
        )
        folio_interno = f"{serie_final}-{folio_final}"

        # =========================================================================
        # 🛡️ CERO RECICLAJE DE FOLIOS: REGLA ATÓMICA ABSOLUTA
        # =========================================================================
        query_duplicada = self.db.query(ReceivableInvoice).filter(
            ReceivableInvoice.folio_interno == folio_interno
        )
        if exclude_invoice_id is not None:
            query_duplicada = query_duplicada.filter(
                ReceivableInvoice.id != exclude_invoice_id
            )
        factura_duplicada = query_duplicada.first()
        if factura_duplicada:
            raise HTTPException(
                status_code=409,
                detail=f"El folio {folio_interno} ya existe en el sistema. Prohibido repetir o reciclar folios.",
            )
        # =========================================================================

        clave_servicio_final, desc_concepto_factura, ref_cliente_final = (
            self._resolver_concepto_sat_y_referencia(
                viaje=viaje,
                is_nominal=is_nominal,
                clave_override=clave_servicio_override,
                descripcion_override=descripcion_concepto_override,
            )
        )
        desc_concepto_pdf = desc_concepto_factura

        mercancia_real = viaje.descripcion_mercancia or "CARGA GENERAL"
        desc_mercancia_fisica_pdf = (
            mercancia_real.split("|")[-1].strip()
            if "|" in mercancia_real
            else mercancia_real
        )

        raw_rfc = getattr(operador, "rfc", "")
        rfc_op_final = (
            re.sub(r"[^A-Z0-9Ñ]", "", raw_rfc.upper().strip()) if raw_rfc else ""
        )

        direccion_cliente_real = (
            str(
                getattr(cliente, "direccion_fiscal", "DOMICILIO CONOCIDO")
                or "DOMICILIO CONOCIDO"
            )
            .replace("|", "")
            .strip()[:110]
        )
        direccion_destino_real = (
            str(
                getattr(
                    subcliente, "direccion", viaje.destination or "DOMICILIO CONOCIDO"
                )
            )
            .replace("|", "")
            .strip()[:110]
        )

        return {
            "id_ccp": "CCC" + str(uuid.uuid4()).upper()[3:],
            "serie": serie_final,
            "folio": str(folio_final),
            "folio_interno": folio_interno,
            "fecha": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "subtotal": f"{subtotal:.2f}",
            "iva": f"{iva:.2f}",
            "retenciones": f"{retenciones:.2f}",
            "total": f"{total:.2f}",
            "forma_pago": getattr(cliente, "forma_pago", "99") or "99",
            "metodo_pago": getattr(cliente, "metodo_pago", "PPD") or "PPD",
            "moneda": getattr(cliente, "moneda", "MXN").value if hasattr(getattr(cliente, "moneda", "MXN"), "value") else str(getattr(cliente, "moneda", "MXN") or "MXN").split(".")[-1],
            "tc": "1",
            "tipo_comprobante": "I",
            "condiciones_pago": (
                f"EN {getattr(cliente, 'dias_credito', 0)} DIAS"
                if getattr(cliente, "dias_credito", 0) > 0
                else "CONTADO"
            ),
            "descripcion_concepto": desc_concepto_factura,
            "descripcion_concepto_pdf": desc_concepto_pdf,
            "clave_prod_serv": clave_servicio_final,
            "rfc_cliente": getattr(cliente, "rfc", "") or "XAXX010101000",
            "nombre_cliente": getattr(cliente, "razon_social", "PUBLICO EN GENERAL"),
            "cp_cliente": getattr(cliente, "codigo_postal_fiscal", ""),
            "direccion_cliente": direccion_cliente_real,
            "cp_destino": cp_destino_fisico,
            "regimen_cliente": getattr(cliente, "regimen_fiscal", "601"),
            "uso_cfdi": getattr(cliente, "uso_cfdi", "G03") or "G03",
            "distancia_total": distancia_real,
            "peso_bruto": getattr(viaje, "peso_toneladas", 0) * 1000,
            "sat_clave_producto": clave_mercancia_final,
            "es_material_peligroso": es_peligroso_final,
            "flag_peligroso_catalogo": catalogo_peligroso,
            "cve_material_peligroso": cve_limpia,
            "embalaje": getattr(viaje, "embalaje", ""),
            "descripcion_mercancia": mercancia_real,
            "permiso_sct": getattr(unidad, "permiso_sct_tipo", "") or "TPAF01",
            "num_permiso": getattr(unidad, "permiso_sct_folio", "") or "123456",
            "config_vehicular": getattr(unidad, "config_vehicular_sat", "T3S2")
            or "T3S2",
            "peso_bruto_vehicular": "15000",
            "placas": (
                getattr(unidad, "placas", "XXXXXX").replace("-", "")
                if unidad
                else "XXXXXX"
            ),
            "anio_modelo": str(getattr(unidad, "year", "2020")) if unidad else "2020",
            "aseguradora": getattr(unidad, "aseguradora_resp_civil", "")
            or "NO REGISTRADA",
            "poliza": getattr(unidad, "poliza_resp_civil", "") or "S/P",
            "aseguradora_med_ambiente": (
                unidad.aseguradora_ambiental.nombre
                if unidad and getattr(unidad, "aseguradora_ambiental", None)
                else ""
            ),
            "poliza_med_ambiente": getattr(unidad, "poliza_med_ambiente", "") or "",
            "subtipo_remolque": get_sat_trailer_code(getattr(r1, "tipo", "")),
            "placa_remolque_1": (
                getattr(r1, "placas", "1XXXX99").replace("-", "") if r1 else "1XXXX99"
            ),
            "subtipo_remolque_2": get_sat_trailer_code(getattr(r2, "tipo", "")),
            "placa_remolque_2": (
                getattr(r2, "placas", "1XXXX99").replace("-", "") if r2 else "1XXXX99"
            ),
            "rfc_operador": rfc_op_final,
            "nombre_operador": (
                getattr(operador, "name", "OPERADOR") if operador else "OPERADOR"
            ),
            "licencia": (
                getattr(operador, "license_number", "LIC123") if operador else "LIC123"
            ),
            "estado_destino": estado_dest,
            "municipio_destino": municipio_dest,
            "domicilio_origen": str(viaje.origin or "DOMICILIO CONOCIDO")
            .replace("|", "")
            .strip()[:110],
            "domicilio_destino": direccion_destino_real,
            "leyenda_legal": self.leyenda_legal_db,
            "ocultar_montos": ocultar_montos,
            "cantidad": "1",
            "bienes_transp": clave_mercancia_final,
            "descripcion_mercancia_pdf": desc_mercancia_fisica_pdf,
            "contenedor_1": getattr(viaje, "contenedor_1", ""),
            "contenedor_2": getattr(viaje, "contenedor_2", ""),
            "referencia_cliente": ref_cliente_final,
            "subcliente_nombre": (
                getattr(
                    subcliente,
                    "nombre",
                    getattr(cliente, "razon_social", "PUBLICO EN GENERAL"),
                )
                if subcliente
                else getattr(cliente, "razon_social", "PUBLICO EN GENERAL")
            ),
            "subcliente_telefono": getattr(subcliente, "telefono", ""),
            "subcliente_correo": getattr(
                subcliente, "correo_electronico", getattr(subcliente, "correo", "")
            ),
            "subcliente_direccion": direccion_destino_real,
            "tipo_operacion": str(
                getattr(viaje, "tipo_operacion", "nacional") or "nacional"
            ).lower(),
            "booking_referencia": getattr(viaje, "booking_referencia", "") or "",
            "pedimento": getattr(viaje, "pedimento", "") or "",
        }
   
    # =========================================================================
    # LÓGICA CARTA PORTE (LOGÍSTICA)
    # =========================================================================

    def _armar_xml_sin_sello(self, d: dict, relacion_uuid: str = None) -> str:

        if str(d.get("clave_prod_serv")).strip() == "78121605":
            d["clave_prod_serv"] = "78101802"
        if str(d.get("sat_clave_producto")).strip() == "78121605":
            d["sat_clave_producto"] = "78101802"

        desc_concepto_xml = html.escape(
            str(d.get("descripcion_concepto", ""))
            .replace(" | ", " - ")
            .replace("|", "-")
        )

        desc_extra = ""
        if d.get("contenedor_1"):
            desc_extra += f" - Contenedor: {d['contenedor_1']}"
        if d.get("contenedor_2"):
            desc_extra += f" / {d['contenedor_2']}"
        if d.get("pedimento"):
            desc_extra += f" - Pedimento: {d['pedimento']}"
        ref_xml = str(
            d.get("referencia_cliente") or d.get("booking_referencia") or ""
        ).strip()
        if ref_xml and ref_xml not in ["S/R", "N/A"]:
            desc_extra += f" - Ref: {ref_xml}"

        desc_mercancia_xml = html.escape(
            (str(d.get("descripcion_mercancia", "")) + desc_extra)
            .replace(" | ", " - ")
            .replace("|", "-")
        )

        es_exportacion = d.get("tipo_operacion", "nacional") == "exportacion"
        ref_bkg = (
            f' Referencia="{xml_clean(d.get("booking_referencia"))}"'
            if d.get("booking_referencia")
            else ""
        )

        mun_emi_attr = (
            f' Municipio="{self.emisor_municipio}"'
            if getattr(self, "emisor_municipio", "") not in [None, "", "None"]
            else ""
        )

        cp_dest = str(d.get("cp_destino", ""))
        mun_dest = str(d.get("municipio_destino", ""))

        if cp_dest == "54072" or mun_dest in ["None", "", "null"]:
            mun_dest_attr = ""
        else:
            mun_dest_attr = f' Municipio="{mun_dest}"'

        if es_exportacion:
            ubicaciones_xml = f"""
            <cartaporte31:Ubicaciones>
                <cartaporte31:Ubicacion TipoUbicacion="Origen" RFCRemitenteDestinatario="{xml_clean(d['rfc_cliente'])}" NombreRemitenteDestinatario="{xml_clean(d['nombre_cliente'])}" FechaHoraSalidaLlegada="{d['fecha']}">
                    <cartaporte31:Domicilio Calle="DOMICILIO CONOCIDO"{mun_dest_attr} Estado="{d['estado_destino']}" Pais="MEX" CodigoPostal="{d['cp_destino']}"{ref_bkg} />
                </cartaporte31:Ubicacion>
                <cartaporte31:Ubicacion TipoUbicacion="Destino" RFCRemitenteDestinatario="{xml_clean(self.emisor_rfc)}" NombreRemitenteDestinatario="{xml_clean(self.emisor_nombre)}" FechaHoraSalidaLlegada="{d['fecha']}" DistanciaRecorrida="{d.get('total_dist_rec', d.get('distancia_total'))}">
                    <cartaporte31:Domicilio{mun_emi_attr} Estado="{self.emisor_estado}" Pais="MEX" CodigoPostal="{self.emisor_cp}" />
                </cartaporte31:Ubicacion>
            </cartaporte31:Ubicaciones>"""
        else:
            ubicaciones_xml = f"""
            <cartaporte31:Ubicaciones>
                <cartaporte31:Ubicacion TipoUbicacion="Origen" RFCRemitenteDestinatario="{xml_clean(self.emisor_rfc)}" NombreRemitenteDestinatario="{xml_clean(self.emisor_nombre)}" FechaHoraSalidaLlegada="{d['fecha']}">
                    <cartaporte31:Domicilio{mun_emi_attr} Estado="{self.emisor_estado}" Pais="MEX" CodigoPostal="{self.emisor_cp}"{ref_bkg} />
                </cartaporte31:Ubicacion>
                <cartaporte31:Ubicacion TipoUbicacion="Destino" RFCRemitenteDestinatario="{xml_clean(d['rfc_cliente'])}" NombreRemitenteDestinatario="{xml_clean(d['nombre_cliente'])}" FechaHoraSalidaLlegada="{d['fecha']}" DistanciaRecorrida="{d.get('total_dist_rec', d.get('distancia_total'))}">
                    <cartaporte31:Domicilio Calle="DOMICILIO CONOCIDO"{mun_dest_attr} Estado="{d['estado_destino']}" Pais="MEX" CodigoPostal="{d['cp_destino']}" />
                </cartaporte31:Ubicacion>
            </cartaporte31:Ubicaciones>"""

        relacion_xml = (
            f'\n    <cfdi:CfdiRelacionados TipoRelacion="04">\n        <cfdi:CfdiRelacionado UUID="{str(relacion_uuid).strip()}" />\n    </cfdi:CfdiRelacionados>'
            if relacion_uuid
            else ""
        )

        remolques_xml = f'<cartaporte31:Remolque SubTipoRem="{d.get("subtipo_remolque", "CTR004")}" Placa="{xml_clean(d.get("placa_remolque_1", "1XXXX99"))}" />'
        if d.get("placa_remolque_2") and d["placa_remolque_2"] != "1XXXX99":
            remolques_xml += f'\n                    <cartaporte31:Remolque SubTipoRem="{d.get("subtipo_remolque_2", "CTR004")}" Placa="{xml_clean(d["placa_remolque_2"])}" />'

        clave_prod_xml = html.escape(str(d.get("sat_clave_producto", "01010101")))
        flag_cat = str(d.get("flag_peligroso_catalogo", "0,1")).strip()
        mat_peligroso_attr = ""
        es_peligroso_final_xml = False

        if flag_cat == "0":
            mat_peligroso_attr = ""
        elif flag_cat == "1":
            mat_peligroso_attr = ' MaterialPeligroso="Sí"'
            es_peligroso_final_xml = True
            if d.get("cve_material_peligroso"):
                mat_peligroso_attr += f' CveMaterialPeligroso="{xml_clean(d.get("cve_material_peligroso"))}" Embalaje="{xml_clean(d.get("embalaje"))}"'
        else:
            es_peligroso_str = "Sí" if d.get("es_material_peligroso") else "No"
            mat_peligroso_attr = f' MaterialPeligroso="{es_peligroso_str}"'
            if es_peligroso_str == "Sí":
                es_peligroso_final_xml = True
                if d.get("cve_material_peligroso"):
                    mat_peligroso_attr += f' CveMaterialPeligroso="{xml_clean(d.get("cve_material_peligroso"))}" Embalaje="{xml_clean(d.get("embalaje"))}"'

        seguro_ambiental_attr = ""
        if (
            es_peligroso_final_xml
            and d.get("aseguradora_med_ambiente")
            and d.get("poliza_med_ambiente")
        ):
            seguro_ambiental_attr = f' AseguraMedAmbiente="{xml_clean(d.get("aseguradora_med_ambiente"))}" PolizaMedAmbiente="{xml_clean(d.get("poliza_med_ambiente"))}"'

        return f"""<?xml version="1.0" encoding="UTF-8"?>
<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:cartaporte31="http://www.sat.gob.mx/CartaPorte31" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="http://www.sat.gob.mx/cfd/4 http://www.sat.gob.mx/sitio_internet/cfd/4/cfdv40.xsd http://www.sat.gob.mx/CartaPorte31 http://www.sat.gob.mx/sitio_internet/cfd/CartaPorte/CartaPorte31.xsd" Version="4.0" Fecha="{d['fecha']}" Serie="{d['serie']}" Folio="{d['folio']}"  FormaPago="{d.get('forma_pago', '99')}" CondicionesDePago="CONTADO" SubTotal="{d['subtotal']}" Moneda="{d.get('moneda', 'MXN')}" TipoCambio="{d.get('tc', '1')}" Total="{d['total']}" TipoDeComprobante="I" Exportacion="01" MetodoPago="{d.get('metodo_pago', 'PPD')}" LugarExpedicion="{self.emisor_cp}">{relacion_xml}
    <cfdi:Emisor Rfc="{xml_clean(self.emisor_rfc)}" Nombre="{xml_clean(self.emisor_nombre)}" RegimenFiscal="{self.emisor_regimen}" />
    <cfdi:Receptor Rfc="{xml_clean(d['rfc_cliente'])}" Nombre="{xml_clean(d['nombre_cliente'])}" DomicilioFiscalReceptor="{d['cp_cliente']}" RegimenFiscalReceptor="{d['regimen_cliente']}" UsoCFDI="{d['uso_cfdi']}" />
    <cfdi:Conceptos>
        <cfdi:Concepto ClaveProdServ="{d['clave_prod_serv']}" NoIdentificacion="001" Cantidad="1.00" ClaveUnidad="E48" Unidad="SRV" Descripcion="{desc_concepto_xml}" ValorUnitario="{d['subtotal']}" Importe="{d['subtotal']}" ObjetoImp="02">
            <cfdi:Impuestos>
                <cfdi:Traslados><cfdi:Traslado Base="{d['subtotal']}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.160000" Importe="{d['iva']}" /></cfdi:Traslados>
                <cfdi:Retenciones><cfdi:Retencion Base="{d['subtotal']}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.040000" Importe="{d['retenciones']}" /></cfdi:Retenciones>
            </cfdi:Impuestos>
        </cfdi:Concepto>
    </cfdi:Conceptos>
    <cfdi:Impuestos TotalImpuestosRetenidos="{d['retenciones']}" TotalImpuestosTrasladados="{d['iva']}">
        <cfdi:Retenciones><cfdi:Retencion Impuesto="002" Importe="{d['retenciones']}" /></cfdi:Retenciones>
        <cfdi:Traslados><cfdi:Traslado Base="{d['subtotal']}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.160000" Importe="{d['iva']}" /></cfdi:Traslados>
    </cfdi:Impuestos>
    <cfdi:Complemento>
        <cartaporte31:CartaPorte Version="3.1" IdCCP="{d['id_ccp']}" TranspInternac="No" TotalDistRec="{d.get('total_dist_rec', d.get('distancia_total'))}">
            {ubicaciones_xml}
            <cartaporte31:Mercancias PesoBrutoTotal="{d['peso_bruto']}" UnidadPeso="KGM" NumTotalMercancias="1">
                <cartaporte31:Mercancia BienesTransp="{clave_prod_xml}" Descripcion="{desc_mercancia_xml}" Cantidad="1" ClaveUnidad="H87" PesoEnKg="{d['peso_bruto']}" Unidad="pza"{mat_peligroso_attr} />
                <cartaporte31:Autotransporte PermSCT="{xml_clean(d['permiso_sct'])}" NumPermisoSCT="{xml_clean(d['num_permiso'])}">
                    <cartaporte31:IdentificacionVehicular ConfigVehicular="{d['config_vehicular']}" PesoBrutoVehicular="{d['peso_bruto_vehicular']}" PlacaVM="{xml_clean(d['placas'])}" AnioModeloVM="{d['anio_modelo']}" />
                    <cartaporte31:Seguros AseguraRespCivil="{xml_clean(d['aseguradora'])}" PolizaRespCivil="{xml_clean(d['poliza'])}"{seguro_ambiental_attr} />
                    <cartaporte31:Remolques>{remolques_xml}</cartaporte31:Remolques>
                </cartaporte31:Autotransporte>
            </cartaporte31:Mercancias>
            <cartaporte31:FiguraTransporte>
                <cartaporte31:TiposFigura TipoFigura="01" RFCFigura="{xml_clean(d['rfc_operador'])}" NombreFigura="{xml_clean(d['nombre_operador'])}" NumLicencia="{xml_clean(d['licencia'])}">
                    <cartaporte31:Domicilio Municipio="{self.emisor_municipio}" Estado="{self.emisor_estado}" Pais="MEX" CodigoPostal="{self.emisor_cp}" />
                </cartaporte31:TiposFigura>
            </cartaporte31:FiguraTransporte>
        </cartaporte31:CartaPorte>
    </cfdi:Complemento>
</cfdi:Comprobante>""".strip()

   
    def _importar_comprobante_ws(
        self,
        data,
        relacion_uuid=None,
        factura_db: Optional[ReceivableInvoice] = None,
    ):
        logger.info("Generando XML Carta Porte y enviando al PAC...")

        # =================================================================
        # 🛡️ FIX DEFINITIVO SAT [CFDI40149] - SINCRONIZACIÓN DE CP GENÉRICO
        # =================================================================
        rfc_final_xml = str(data.get("rfc_cliente", "")).strip().upper()
        if rfc_final_xml in ["XAXX010101000", "XEXX010101000"]:
            data["cp_cliente"] = str(self.emisor_cp).strip()
            data["regimen_cliente"] = "616"
            data["uso_cfdi"] = "S01"
            logger.debug(
                f"⚠️ Sincronizando CP a {data['cp_cliente']} por regla de RFC Genérico."
            )
        # =================================================================

        xml_base = self._armar_xml_sin_sello(data, relacion_uuid)

        with open(self.path_cer, "rb") as f:
            cer_data = f.read()
            cert = x509.load_der_x509_certificate(cer_data, default_backend())
            cert_b64 = base64.b64encode(cer_data).decode("utf-8").replace("\n", "")
            sn_hex = format(cert.serial_number, "x")
            no_certificado = "".join([sn_hex[i] for i in range(1, len(sn_hex), 2)])
            data["cert_emisor"] = no_certificado

        xml_con_cert = xml_base.replace(
            "<cfdi:Comprobante",
            f'<cfdi:Comprobante NoCertificado="{no_certificado}" Certificado="{cert_b64}"',
        )
        sello_b64, cadena_original = self._generar_sello_xslt(
            xml_con_cert.encode("utf-8")
        )
        xml_sellado = xml_con_cert.replace(
            "<cfdi:Comprobante", f'<cfdi:Comprobante Sello="{sello_b64}"'
        )

        try:
            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)

            # --- INICIO DE LOGS AÑADIDOS ---
            logger.debug("======================================================")
            logger.debug("⬆️ [SAT/PAC] ENVIANDO PETICIÓN TIMBRADO CARTA PORTE ⬆️")
            logger.debug(f"XML Sellado (Payload): \n{xml_sellado}")
            logger.debug("======================================================")

            result = client_zeep.service.timbrar(
                self.pac_user, self.pac_pass, xml_sellado.encode("utf-8"), False
            )

            logger.debug("======================================================")
            logger.debug("⬇️ [SAT/PAC] RESPUESTA RECIBIDA CARTA PORTE ⬇️")
            logger.debug(
                f"Status General PAC: {getattr(result, 'status', 'N/A')} | Mensaje: {getattr(result, 'mensaje', 'N/A')}"
            )

            if self.history.last_received:
                raw_response = etree.tostring(
                    self.history.last_received["envelope"], pretty_print=True
                ).decode()
                logger.debug(f"SOAP Response RAW: \n{raw_response}")
            logger.debug("======================================================")
            # --- FIN DE LOGS AÑADIDOS ---

            if int(getattr(result, "status", 0)) != 200:
                raise HTTPException(
                    status_code=400, detail=f"Error PAC: {result.mensaje}"
                )
            res_sat = result.resultados[0]
            if int(getattr(res_sat, "status", 0)) != 200:
                raise HTTPException(
                    status_code=400, detail=f"Error SAT: {res_sat.mensaje}"
                )

            uuid_timbrado = res_sat.uuid
            logger.info(f"¡FACTURA TIMBRADA! UUID: {uuid_timbrado}")
            raw_cfdi = res_sat.cfdiTimbrado
            cfdi_bytes = (
                raw_cfdi.encode("utf-8") if isinstance(raw_cfdi, str) else raw_cfdi
            )

            self._guardar_xml_disco(cfdi_bytes, uuid_timbrado)

            if factura_db is not None:
                try:
                    root_tmp = etree.fromstring(cfdi_bytes)
                    s_real = root_tmp.get("Serie")
                    f_real = root_tmp.get("Folio")
                    if s_real and f_real:
                        factura_db.folio_interno = f"{s_real}-{f_real}"
                except Exception:
                    pass
                factura_db.uuid = uuid_timbrado
                factura_db.status_sat = "TIMBRADA"
                factura_db.pdf_url = f"/api/sat/invoice/{uuid_timbrado}/pdf"
                factura_db.xml_url = f"/api/sat/invoice/{uuid_timbrado}/xml"
                if factura_db.trip:
                    factura_db.trip.uuid_fiscal = uuid_timbrado
                    factura_db.trip.estatus = "facturado"
                self.db.commit()

            try:
                root = etree.fromstring(cfdi_bytes)
                ns = {
                    "cfdi": "http://www.sat.gob.mx/cfd/4",
                    "tfd": "http://www.sat.gob.mx/TimbreFiscalDigital",
                }
                tfd_node = root.xpath("//tfd:TimbreFiscalDigital", namespaces=ns)[0]
                s_sat = tfd_node.get("SelloSAT", "0000")
                c_sat = tfd_node.get("NoCertificadoSAT", "0000")
                s_emi = root.xpath("//cfdi:Comprobante/@Sello", namespaces=ns)[0]
                fecha_timbrado_sat = tfd_node.get("FechaTimbrado")
                data["fecha_sat_con_hora"] = fecha_timbrado_sat
                cadena_original_tfd = f"||{tfd_node.get('Version', '1.1')}|{uuid_timbrado}|{tfd_node.get('FechaTimbrado')}|{tfd_node.get('RfcProvCertif')}|{tfd_node.get('SelloCFD')}|{c_sat}||"

                total_float = _clean_float(data.get("total", 0))
                importe_letra = formatear_importe_letra(total_float, data.get("moneda", "MXN"))

                qr_string = f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx?id={uuid_timbrado}&re={self.emisor_rfc}&rr={data.get('rfc_cliente', '')}&tt={total_float:.2f}&fe={s_emi[-8:]}"
                qr = qrcode.QRCode(version=1, box_size=10, border=2)
                qr.add_data(qr_string)
                qr.make(fit=True)
                buffer = BytesIO()
                qr.make_image(fill_color="black", back_color="white").save(
                    buffer, format="PNG"
                )

                self._generar_pdf_con_diseno(
                    data,
                    uuid_timbrado,
                    buffer.getvalue(),
                    s_sat,
                    s_emi,
                    c_sat,
                    cadena_original_tfd,
                    importe_letra,
                )
            except Exception as e:
                logger.error(f"Error generando PDF: {e}")

            class PACResult:
                pass

            ret = PACResult()
            ret.uuid = uuid_timbrado

            try:
                root_xml = etree.fromstring(cfdi_bytes)
                ret.serie = root_xml.get("Serie")
                ret.folio = root_xml.get("Folio")
            except Exception:
                ret.serie = None
                ret.folio = None

            return ret

        except Exception as e:
            logger.error(f"Error en comunicación con PAC: {e}")
            raise HTTPException(
                status_code=500, detail=f"Error al timbrar Carta Porte: {str(e)}"
            )
   
    def _generar_pdf_con_diseno(
        self,
        d: dict,
        uuid,
        qr_bytes,
        s_sat,
        s_emi,
        c_sat,
        cadena_original,
        importe_letra,
    ):
        import re

        dir_cliente = d.get("direccion_cliente", "")
        cp_cliente = d.get("cp_cliente", "")

        if dir_cliente and cp_cliente:
            tiene_cp_texto = re.search(
                r"(?i)\b(c\.?\s*p\.?|código\s*postal|codigo\s*postal)\b",
                str(dir_cliente),
            )
            tiene_cp_numero = str(cp_cliente).strip() in str(dir_cliente)

            if not (tiene_cp_texto or tiene_cp_numero):
                d["direccion_cliente"] = (
                    f"{str(dir_cliente).rstrip(', ')}, C.P. {cp_cliente}"
                )

        logo_path = self.templates_dir / "assets" / "logo-black.png"
        logo_src = (
            f"data:image/png;base64,{base64.b64encode(open(logo_path, 'rb').read()).decode('utf-8')}"
            if logo_path.exists()
            else ""
        )
        qr_src = f"data:image/png;base64,{base64.b64encode(qr_bytes).decode('utf-8')}"

        def chunk_b64(text, length=105):
            if not text:
                return ""
            text = str(text).replace(" ", "").replace("\n", "").replace("\r", "")
            return " ".join([text[i : i + length] for i in range(0, len(text), length)])

        subtotal_str = f"{_clean_float(d.get('subtotal', 0)):,.2f}"
        iva_str = f"{_clean_float(d.get('iva', 0)):,.2f}"
        retenciones_str = f"{_clean_float(d.get('retenciones', 0)):,.2f}"

        total_str = f"{_clean_float(d.get('total', d.get('monto_total', 0))):,.2f}"

        partes_extra = [f"Folio: {d.get('folio_interno', d.get('folio', ''))}"]
        ref_pdf = str(
            d.get("referencia_cliente") or d.get("booking_referencia") or ""
        ).strip()
        if ref_pdf and ref_pdf not in ["S/R", "N/A"]:
            partes_extra.append(f"Ref: {ref_pdf}")
        conts_pdf = " / ".join(
            [
                c
                for c in [d.get("contenedor_1"), d.get("contenedor_2")]
                if c and c != "N/A"
            ]
        )
        if conts_pdf:
            partes_extra.append(f"Cont: {conts_pdf}")
        detalles_extra_str = " | ".join(partes_extra)

        conceptos_render = []
        for c in d.get("conceptos", []):
            precio_val = c.get("precio_unitario") or c.get("precioUnitario") or c.get("precio") or c.get("importe", 0)
            importe_val = c.get("importe", 0)
            
            conceptos_render.append({
                "clave": c.get("clave_prod_serv") or c.get("claveProdServ") or c.get("clave") or "84111506",
                "cantidad": str(c.get("cantidad", "1.00")),
                "unidad": c.get("clave_unidad") or c.get("claveUnidad") or c.get("unidad") or "E48",
                "descripcion": c.get("descripcion", ""),
                "detalles_extra": detalles_extra_str,
                "precio": f"{_clean_float(precio_val):,.2f}",
                "importe": f"{_clean_float(importe_val):,.2f}",
            })
            
        if not conceptos_render:
            conceptos_render = [
                {
                    "clave": d.get("clave_prod_serv", "78101802"),
                    "cantidad": "1.00",
                    "unidad": "ACT" if "Pago" in d.get("descripcion_concepto", "") else "E48 - SRV",
                    "descripcion": d.get("descripcion_concepto_pdf", d.get("descripcion_concepto", "PAGO")),
                    "detalles_extra": detalles_extra_str,
                    "precio": subtotal_str,
                    "importe": subtotal_str,
                }
            ]
        
        
        
        
        
        

        es_pel_pdf = "Sí" if d.get("es_material_peligroso") else "No"
        info_material_peligroso = f"Material Peligroso: {es_pel_pdf}"
        if es_pel_pdf == "Sí":
            info_material_peligroso += f" | Clave ONU: {d.get('cve_material_peligroso', '')} | Embalaje: {d.get('embalaje', '')}"

        fallback_domicilio = d.get(
            "domicilio_destino"
        ) or f"{d.get('municipio_destino', '')}, {d.get('estado_destino', '')}, C.P. {d.get('cp_destino', '')}".strip(
            ", "
        )

        raw_fecha = d.get("fecha_sat_con_hora") or d.get("fecha", "")
        fecha_limpia = raw_fecha.replace("T", " ")

        context = {
            **d,
            "subtotal": subtotal_str,
            "iva": iva_str,
            "retenciones": retenciones_str,
            "total": total_str,
            "peso_bruto": f"{_clean_float(d.get('peso_bruto', 0)):,.2f}",
            "distancia_total": f"{int(_clean_float(d.get('total_dist_rec', d.get('distancia_total', 0)))):,}",
            "conceptos": conceptos_render,
            "rfc_emisor": self.emisor_rfc,
            "nombre_emisor": self.emisor_nombre,
            "cp_emisor": self.emisor_cp,
            "regimen_emisor": self.emisor_regimen,
            "uuid": uuid,
            "folio_interno": d.get(
                "folio_interno", f"{d.get('serie', 'F')}-{d.get('folio', '')}"
            ),
            "fecha_emision": fecha_limpia,
            "logo_src": logo_src,
            "qr_src": qr_src,
            "metodo_pago": d.get("metodo_pago", "PPD"),
            "type_comprobante": "I (Ingreso)",
            "moneda": d.get("moneda", "MXN"),
            "tc": str(d.get("tc", "1")),
            "forma_pago": d.get("forma_pago", "99"),
            "condiciones_pago": d.get("condiciones_pago", "CONTADO"),
            "cert_sat": c_sat,
            "cert_emisor": d.get("cert_emisor", "00001000000000000000"),
            "sello_sat": chunk_b64(s_sat),
            "sello_emisor": chunk_b64(s_emi),
            "cadena_original": chunk_b64(cadena_original),
            "importe_letra": importe_letra,
            "id_ccp": d.get("id_ccp", ""),
            "remitente_nombre": self.emisor_nombre,
            "remitente_rfc": self.emisor_rfc,
            "fecha_salida": d.get("fecha", ""),
            "domicilio_origen": d.get("domicilio_origen", "N/A"),
            "destinatario_nombre": d.get("nombre_cliente", ""),
            "destinatario_rfc": d.get("rfc_cliente", ""),
            "fecha_llegada": d.get("fecha", ""),
            "domicilio_destino": fallback_domicilio,
            "leyenda_legal": d.get("leyenda_legal", self.leyenda_legal_db),
            "info_material_peligroso": info_material_peligroso,
            "tipo_operacion": str(d.get("tipo_operacion", "nacional")).lower(),
            "booking_referencia": d.get("booking_referencia", ""),
            "pedimento": d.get("pedimento", ""),
        }

        env = Environment(loader=FileSystemLoader(str(self.templates_dir)))
        html_out = env.get_template("carta_porte.html").render(context)
        pdf_path = self.storage_dir / f"{uuid}.pdf"
        HTML(string=html_out, base_url=self.templates_dir.as_uri()).write_pdf(
            str(pdf_path)
        )



    def _armar_xml_libre_sin_sello(self, d: dict, relacion_uuid: str = None) -> str:
        relacion_xml = ""
        if relacion_uuid:
            relacion_xml = f'\n    <cfdi:CfdiRelacionados TipoRelacion="{d.get("tipo_relacion", "04")}">\n        <cfdi:CfdiRelacionado UUID="{str(relacion_uuid).strip()}" />\n    </cfdi:CfdiRelacionados>'

        # 🛠️ FIX CFDI40119 BLINDADO: Redondear a 2 decimales y forzar el Total matemático exacto
        subtotal_float = round(float(d["subtotal"]), 2)
        iva_float = round(float(d["iva"]), 2)
        ret_float = round(float(d["retenciones"]), 2)
        
        total_calculado = round(subtotal_float + iva_float - ret_float, 2)
        d["total"] = f"{total_calculado:.2f}"

        # 1. Armar nodos de impuestos a nivel CONCEPTO iterando el arreglo
        conceptos_xml = ""
        for c in d.get("conceptos", []):
            imp_c = float(c.get("importe", 0))
            iva_c = imp_c * 0.16 if iva_float > 0 else 0
            ret_c = imp_c * 0.04 if ret_float > 0 else 0

            traslados_xml = f'<cfdi:Traslados><cfdi:Traslado Base="{imp_c:.2f}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.160000" Importe="{iva_c:.2f}" /></cfdi:Traslados>' if iva_c > 0 else ""
            retenciones_xml = f'<cfdi:Retenciones><cfdi:Retencion Base="{imp_c:.2f}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.040000" Importe="{ret_c:.2f}" /></cfdi:Retenciones>' if ret_c > 0 else ""

            impuestos_xml = ""
            if traslados_xml or retenciones_xml:
                impuestos_xml = f"<cfdi:Impuestos>\n                {traslados_xml}\n                {retenciones_xml}\n            </cfdi:Impuestos>"

            obj_imp = "02" if impuestos_xml else "01"
            
            # Tolerancia a diferentes formatos
            clave = html.escape(str(c.get("clave_prod_serv", c.get("claveProdServ", c.get("clave", "84111506")))))
            unidad = html.escape(str(c.get("clave_unidad", c.get("claveUnidad", c.get("unidad", "E48")))))
            desc = html.escape(str(c.get("descripcion", "Servicio")).replace(" | ", " - ").replace("|", "-"))
            cant = float(c.get("cantidad", 1))
            pu = float(c.get("precio_unitario", c.get("precioUnitario", c.get("precio", imp_c))))

            conceptos_xml += f"""
        <cfdi:Concepto ClaveProdServ="{clave}" NoIdentificacion="001" Cantidad="{cant:.2f}" ClaveUnidad="{unidad}" Unidad="SRV" Descripcion="{desc}" ValorUnitario="{pu:.2f}" Importe="{imp_c:.2f}" ObjetoImp="{obj_imp}">
            {impuestos_xml}
        </cfdi:Concepto>"""

        # 2. Armar nodos de impuestos a nivel GLOBAL (Totales)
        global_traslados = f'<cfdi:Traslados><cfdi:Traslado Base="{subtotal_float:.2f}" Impuesto="002" TipoFactor="Tasa" TasaOCuota="0.160000" Importe="{iva_float:.2f}" /></cfdi:Traslados>' if iva_float > 0 else ""
        global_retenciones = f'<cfdi:Retenciones><cfdi:Retencion Impuesto="002" Importe="{ret_float:.2f}" /></cfdi:Retenciones>' if ret_float > 0 else ""

        global_impuestos = ""
        if global_traslados or global_retenciones:
            attr_ret = f' TotalImpuestosRetenidos="{ret_float:.2f}"' if ret_float > 0 else ""
            attr_tras = f' TotalImpuestosTrasladados="{iva_float:.2f}"' if iva_float > 0 else ""
            global_impuestos = f"<cfdi:Impuestos{attr_ret}{attr_tras}>\n        {global_retenciones}\n        {global_traslados}\n    </cfdi:Impuestos>"

        return f"""<?xml version="1.0" encoding="UTF-8"?>
<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="http://www.sat.gob.mx/cfd/4 http://www.sat.gob.mx/sitio_internet/cfd/4/cfdv40.xsd" Version="4.0" Fecha="{d['fecha']}" Serie="{d['serie']}" Folio="{d['folio']}" FormaPago="{d.get('forma_pago', '99')}" CondicionesDePago="{d.get('condiciones_pago', 'CONTADO')}" SubTotal="{d['subtotal']}" Moneda="{d.get('moneda', 'MXN')}" TipoCambio="{d.get('tc', '1')}" Total="{d['total']}" TipoDeComprobante="I" Exportacion="01" MetodoPago="{d.get('metodo_pago', 'PPD')}" LugarExpedicion="{self.emisor_cp}">{relacion_xml}
    <cfdi:Emisor Rfc="{xml_clean(self.emisor_rfc)}" Nombre="{xml_clean(self.emisor_nombre)}" RegimenFiscal="{self.emisor_regimen}" />
    <cfdi:Receptor Rfc="{xml_clean(d['rfc_cliente'])}" Nombre="{xml_clean(d['nombre_cliente'])}" DomicilioFiscalReceptor="{d['cp_cliente']}" RegimenFiscalReceptor="{d['regimen_cliente']}" UsoCFDI="{d['uso_cfdi']}" />
    <cfdi:Conceptos>{conceptos_xml}
    </cfdi:Conceptos>
    {global_impuestos}
</cfdi:Comprobante>""".strip()

    
    def timbrar_factura_existente(
        self, invoice_id: int, forzar_retimbrado: bool = False
    ) -> ReceivableInvoice:
        """
        Intenta timbrar una factura que ya fue creada en la BD pero que se quedó
        en ERROR_SAT, PENDIENTE_TIMBRADO o como borrador.
        """
        from app.modules.logistics.schemas import SatCfdiPayload
        from fastapi import HTTPException

        # 1. Buscar la factura en la BD
        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not factura:
            raise HTTPException(
                status_code=404, detail="Factura no encontrada en la base de datos."
            )

        # 2. Validar que sea elegible para timbrarse
        if factura.status_sat == "TIMBRADA" and factura.uuid:
            raise HTTPException(
                status_code=400,
                detail=f"La factura {factura.folio_interno} ya se encuentra timbrada.",
            )
        if factura.record_status == "E" or factura.estatus == "cancelado":
            raise HTTPException(
                status_code=400,
                detail="No puedes timbrar una factura eliminada o cancelada.",
            )

        # 2.1 Intentar recuperar primero de disco por si ya se había timbrado antes de un corte
        try:
            self.auto_recuperar_factura_disco(invoice_id)
            self.db.refresh(factura)
            if factura.uuid:
                return factura
        except HTTPException:
            pass

        # 2.2 Bloquear retimbrado accidental si quedó colgada esperando respuesta del PAC
        if (
            factura.status_sat in ["PROCESANDO", "PENDIENTE_TIMBRADO"]
            and not forzar_retimbrado
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"La factura {factura.folio_interno} quedó en estatus '{factura.status_sat}'. "
                    "Antes de reenviarla al SAT, abre 'Conciliar / Recuperar SAT' para subir el XML del PAC "
                    "o confirma que no existe en el PAC para forzar el retimbrado."
                ),
            )

        factura.status_sat = "PROCESANDO"
        self.db.commit()

        # 3. Extraer folio y serie de la factura existente
        serie_parts = str(factura.folio_interno).split("-")
        serie_forzada = serie_parts[0] if len(serie_parts) > 1 else "F"
        folio_forzado = (
            serie_parts[1] if len(serie_parts) > 1 else factura.folio_interno
        )

        # CASO A: Es una FACTURA LIBRE (No está ligada a un viaje)
        if not factura.viaje_id:
            cliente = factura.client

            # Buscamos la clave guardada en la factura, si no existe usamos el default 84111506
            clave_sat = getattr(factura, "sat_clave_servicio", getattr(factura, "clave_prod_serv", "84111506")) or "84111506"

            # 🛠️ FIX CFDI40119: Recalcular el total redondeando a 2 decimales cada concepto primero
            sub_r = round(float(factura.subtotal), 2)
            iva_r = round(float(factura.iva), 2)
            ret_r = round(float(factura.retenciones), 2)
            total_r = sub_r + iva_r - ret_r

            data = {
                "serie": serie_forzada,
                "folio": folio_forzado,
                "folio_interno": factura.folio_interno,
                "fecha": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                "subtotal": f"{sub_r:.2f}",
                "iva": f"{iva_r:.2f}",
                "retenciones": f"{ret_r:.2f}",
                "total": f"{total_r:.2f}",
                "forma_pago": factura.forma_pago
                or getattr(cliente, "forma_pago", "99")
                or "99",
                "metodo_pago": factura.metodo_pago
                or getattr(cliente, "metodo_pago", "PPD")
                or "PPD",
                "moneda": str(factura.moneda).split(".")[-1] if factura.moneda else "MXN",
                "condiciones_pago": (
                    f"EN {cliente.dias_credito or 0} DIAS"
                    if getattr(cliente, "dias_credito", 0) > 0
                    else "CONTADO"
                ),
                "descripcion_concepto": factura.concepto,
                "clave_prod_serv": clave_sat,
                "conceptos": [
                    {
                        "clave": clave_sat,
                        "descripcion": factura.concepto or "SERVICIOS",
                        "cantidad": "1.00",
                        "unidad": "E48",
                        "precio": f"{sub_r:.2f}",
                        "importe": f"{sub_r:.2f}",
                    }
                ],
                "rfc_cliente": (cliente.rfc or "XAXX010101000").strip().upper(),
                "nombre_cliente": cliente.razon_social or "PUBLICO EN GENERAL",
                "cp_cliente": cliente.codigo_postal_fiscal or self.emisor_cp,
                "regimen_cliente": cliente.regimen_fiscal or "601",
                "uso_cfdi": cliente.uso_cfdi or "G03",
            }
            try:
                resultado_pac = self._importar_factura_libre_ws(
                    data,
                    relacion_uuid=factura.uuid_relacionado,
                    factura_db=factura,
                )
                factura.uuid = resultado_pac.uuid
                factura.status_sat = "TIMBRADA"
                factura.pdf_url = f"/api/sat/invoice/{factura.uuid}/pdf"
                factura.xml_url = f"/api/sat/invoice/{factura.uuid}/xml"
                self.db.commit()
                return factura
            except Exception as e:
                if is_pac_timeout_error(e):
                    self._marcar_timbrado_pendiente(
                        factura, e, data, factura.uuid_relacionado
                    )
                    raise HTTPException(
                        status_code=202,
                        detail="Timeout del PAC. La factura quedó en PENDIENTE_TIMBRADO.",
                    )

                factura.status_sat = "ERROR_SAT"
                factura.detalle_sat = str(e)
                self.db.commit()
                raise HTTPException(
                    status_code=500, detail=f"Fallo el timbrado libre: {str(e)}"
                )

        # CASO B: Es una CARTA PORTE (Nominal, One Shot o Relacionada)
        else:
            viaje, cliente, unidad, operador, r1, r2 = self._obtener_datos_completos(
                factura.viaje_id, buscar_tramo_carretera=True
            )

            raw_data = self._build_dict_from_models(
                viaje,
                cliente,
                unidad,
                operador,
                r1,
                r2,
                is_nominal=factura.is_nominal,
                ocultar_montos=False,
                serie_forzada=serie_forzada,
                folio_forzado=folio_forzado,
                exclude_invoice_id=factura.id,
            )

            try:
                validador = SatCfdiPayload(**raw_data)
                data = {**raw_data, **validador.model_dump()}
                # 🛡️ FIX AMPERSAND (&)
                if raw_data.get("rfc_cliente"):
                    data["rfc_cliente"] = raw_data["rfc_cliente"]
                if raw_data.get("nombre_cliente"):
                    data["nombre_cliente"] = raw_data["nombre_cliente"]
            except ValidationError as e:
                factura.status_sat = "ERROR_SAT"
                self.db.commit()
                raise HTTPException(
                    status_code=400,
                    detail=f"Error validando Carta Porte: {e.errors()[0]['msg']}",
                )

            try:
                resultado_pac = self._importar_comprobante_ws(
                    data,
                    relacion_uuid=factura.uuid_relacionado,
                    factura_db=factura,
                )
                factura.uuid = resultado_pac.uuid
                factura.status_sat = "TIMBRADA"
                factura.pdf_url = f"/api/sat/invoice/{factura.uuid}/pdf"
                factura.xml_url = f"/api/sat/invoice/{factura.uuid}/xml"
                viaje.uuid_fiscal = factura.uuid
                viaje.estatus = "facturado"
                self.db.commit()
                return factura
            except Exception as e:
                if is_pac_timeout_error(e):
                    self._marcar_timbrado_pendiente(
                        factura, e, data, factura.uuid_relacionado
                    )
                    raise HTTPException(
                        status_code=202,
                        detail="Timeout del PAC. La factura quedó en PENDIENTE_TIMBRADO.",
                    )

                factura.status_sat = "ERROR_SAT"
                factura.detalle_sat = str(e)
                self.db.commit()
                raise HTTPException(
                    status_code=500,
                    detail=f"Fallo el timbrado de Carta Porte: {str(e)}",
                )
                
                
                
    def generar_carta_porte_nominal(
        self, invoice_data: ReceivableInvoiceCreate
    ) -> ReceivableInvoice:
        from app.modules.logistics.schemas import SatCfdiPayload

        viaje, cliente, unidad, operador, r1, r2 = self._obtener_datos_completos(
            invoice_data.viaje_id, buscar_tramo_carretera=True
        )
        raw_data = self._build_dict_from_models(
            viaje,
            cliente,
            unidad,
            operador,
            r1,
            r2,
            is_nominal=True,
            ocultar_montos=False,
            folio_forzado=getattr(invoice_data, "folio_forzado", None),
        )

        factura_pendiente = (
            self.db.query(ReceivableInvoice)
            .filter(
                ReceivableInvoice.viaje_id == viaje.id,
                ReceivableInvoice.is_nominal == True,
                ReceivableInvoice.status_sat == "PENDIENTE_TIMBRADO",
                ReceivableInvoice.record_status != "E",
            )
            .order_by(ReceivableInvoice.id.desc())
            .first()
        )
        if factura_pendiente and factura_pendiente.status_sat in [
            "PROCESANDO",
            "PENDIENTE_TIMBRADO",
        ]:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"La factura {factura_pendiente.folio_interno} ya está en proceso de timbrado o pendiente. "
                    "Por favor NO dé doble clic y espere la respuesta del sistema."
                ),
            )

        try:
            validador = SatCfdiPayload(**raw_data)
            data = {**raw_data, **validador.model_dump()}

            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            if raw_data.get("rfc_cliente"):
                data["rfc_cliente"] = raw_data["rfc_cliente"]
            if raw_data.get("nombre_cliente"):
                data["nombre_cliente"] = raw_data["nombre_cliente"]

        except ValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Validación Carta Porte (Nominal) fallida: {e.errors()[0]['msg']}",
            )

        monto_total = Decimal("1.12")
        dias_credito = getattr(cliente, "dias_credito", 0) if cliente else 0

        nueva_factura = ReceivableInvoice(
            client_id=viaje.client_id,
            sub_client_id=viaje.sub_client_id,
            viaje_id=viaje.id,
            folio_interno=data.get("folio_interno"),
            uuid=None,
            is_nominal=True,
            status_sat="PROCESANDO",
            estatus="pendiente",
            concepto=data.get("descripcion_concepto", "FLETE CARGA GENERAL"),
            monto_total=monto_total,
            saldo_pendiente=monto_total,
            subtotal=Decimal("1.00"),
            iva=Decimal("0.16"),
            retenciones=Decimal("0.04"),
            moneda=data.get("moneda", "MXN"),
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=dias_credito),
            metodo_pago=data.get("metodo_pago", "PUE"),
            forma_pago=data.get("forma_pago", "99"),
            tipo_comprobante="I",
        )
        self.db.add(nueva_factura)
        self.db.commit()
        self.db.refresh(nueva_factura)

        try:
            resultado_pac = self._importar_comprobante_ws(
                data, relacion_uuid=None, factura_db=nueva_factura
            )
            uuid_generado = getattr(resultado_pac, "uuid", None)

            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                nueva_factura.folio_interno = f"{serie_real}-{folio_real}"

            nueva_factura.uuid = uuid_generado
            nueva_factura.status_sat = "TIMBRADA"
            if uuid_generado:
                nueva_factura.pdf_url = f"/api/sat/invoice/{uuid_generado}/pdf"
                nueva_factura.xml_url = f"/api/sat/invoice/{uuid_generado}/xml"
                viaje.uuid_fiscal = uuid_generado
                viaje.estatus = "facturado"

            self.db.commit()
            self.db.refresh(nueva_factura)
            return nueva_factura
        except Exception as e:
            if is_pac_timeout_error(e):
                self._marcar_timbrado_pendiente(nueva_factura, e, data)
                raise HTTPException(
                    status_code=202,
                    detail=(
                        "El PAC tardó en responder. La factura quedó en PENDIENTE_TIMBRADO "
                        "para conciliación/reintento; no se marcó como error definitivo."
                    ),
                )
            nueva_factura.status_sat = "ERROR_SAT"
            self.db.commit()
            raise HTTPException(
                status_code=500, detail=f"Error timbrando factura nominal: {str(e)}"
            )

    def generar_carta_porte_one_shot(
        self, invoice_data: ReceivableInvoiceCreate
    ) -> ReceivableInvoice:
        from app.modules.logistics.schemas import SatCfdiPayload

        uuid_frontend = getattr(invoice_data, "uuid_relacionado", None)

        conceptos_front = getattr(invoice_data, "conceptos", None) or []
        primer_concepto = conceptos_front[0] if len(conceptos_front) > 0 else {}
        clave_front = primer_concepto.get("claveProdServ") or primer_concepto.get(
            "clave_prod_serv"
        )
        desc_front = primer_concepto.get("descripcion")

        viaje, cliente, unidad, operador, r1, r2 = self._obtener_datos_completos(
            invoice_data.viaje_id, buscar_tramo_carretera=True
        )
        raw_data = self._build_dict_from_models(
            viaje,
            cliente,
            unidad,
            operador,
            r1,
            r2,
            is_nominal=False,
            ocultar_montos=False,
            folio_forzado=getattr(invoice_data, "folio_forzado", None),
            clave_servicio_override=clave_front,
            descripcion_concepto_override=desc_front,
        )

        try:
            validador = SatCfdiPayload(**raw_data)
            data = {**raw_data, **validador.model_dump()}

            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            if raw_data.get("rfc_cliente"):
                data["rfc_cliente"] = raw_data["rfc_cliente"]
            if raw_data.get("nombre_cliente"):
                data["nombre_cliente"] = raw_data["nombre_cliente"]

        except ValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Validación Carta Porte fallida: {e.errors()[0]['msg']}",
            )

        monto_total = Decimal(str(_clean_float(data["total"])))
        dias_credito = getattr(cliente, "dias_credito", 0) if cliente else 0

        factura = None
        if not uuid_frontend:
            factura = (
                self.db.query(ReceivableInvoice)
                .filter(
                    ReceivableInvoice.viaje_id == viaje.id,
                    ReceivableInvoice.is_nominal == False,
                    ReceivableInvoice.uuid.is_(None),
                    ReceivableInvoice.record_status != "E",
                )
                .order_by(ReceivableInvoice.id.desc())
                .first()
            )

        if factura:
            if factura.status_sat in ["PROCESANDO", "PENDIENTE_TIMBRADO"]:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"La factura {factura.folio_interno} ya está en proceso de timbrado o pendiente. "
                        "Por favor NO dé doble clic y espere la respuesta del sistema."
                    ),
                )
            factura.status_sat = "PROCESANDO"
            factura.concepto = str(data["descripcion_concepto"])[:255]
            factura.monto_total = monto_total
            factura.subtotal = Decimal(str(_clean_float(data["subtotal"])))
            factura.iva = Decimal(str(_clean_float(data["iva"])))
            factura.retenciones = Decimal(str(_clean_float(data["retenciones"])))
            factura.uuid_relacionado = uuid_frontend
        else:
            factura = ReceivableInvoice(
                client_id=viaje.client_id,
                sub_client_id=viaje.sub_client_id,
                folio_interno=data.get("folio_interno"),
                viaje_id=viaje.id,
                uuid=None,
                uuid_relacionado=uuid_frontend,
                is_nominal=False,
                status_sat="PROCESANDO",
                estatus="pendiente",
                concepto=str(data["descripcion_concepto"])[:255],
                monto_total=monto_total,
                saldo_pendiente=monto_total,
                subtotal=Decimal(str(_clean_float(data["subtotal"]))),
                iva=Decimal(str(_clean_float(data["iva"]))),
                retenciones=Decimal(str(_clean_float(data["retenciones"]))),
                moneda=data.get("moneda", "MXN"),
                fecha_emision=date.today(),
                fecha_vencimiento=date.today() + timedelta(days=dias_credito),
                metodo_pago=data.get("metodo_pago", "PPD"),
                forma_pago=data.get("forma_pago", "99"),
                tipo_comprobante="I",
            )
            self.db.add(factura)

        self.db.commit()
        self.db.refresh(factura)

        try:
            resultado_pac = self._importar_comprobante_ws(
                data, relacion_uuid=uuid_frontend, factura_db=factura
            )
            uuid_generado = getattr(resultado_pac, "uuid", None)

            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                factura.folio_interno = f"{serie_real}-{folio_real}"

            factura.uuid = uuid_generado
            factura.status_sat = "TIMBRADA"
            if uuid_generado:
                factura.pdf_url = f"/api/sat/invoice/{uuid_generado}/pdf"
                factura.xml_url = f"/api/sat/invoice/{uuid_generado}/xml"
                viaje.uuid_fiscal = uuid_generado
                viaje.estatus = "facturado"

            self.db.commit()
            self.db.refresh(factura)
            return factura

        except Exception as e:
            if is_pac_timeout_error(e):
                self._marcar_timbrado_pendiente(factura, e, data, uuid_frontend)
                raise HTTPException(
                    status_code=202,
                    detail=(
                        "El PAC tardó en responder. La factura quedó en PENDIENTE_TIMBRADO "
                        "para conciliación/reintento; no se marcó como error definitivo."
                    ),
                )
            factura.status_sat = "ERROR_SAT"
            self.db.commit()
            logger.error(f"Error timbrando factura ID {factura.id}: {str(e)}")
            raise HTTPException(
                status_code=500, detail=f"Fallo el timbrado ante el PAC. {str(e)}"
            )

    def generar_factura_libre(self, invoice_data: dict) -> ReceivableInvoice:
        """
        Genera y timbra un CFDI 4.0 de Ingreso (Factura Libre / Independiente).
        Toma la descripción exactamente como la escribe el usuario.
        """
        client_id = invoice_data.get("client_id")
        uuid_relacionado = invoice_data.get("uuid_relacionado")
        viaje_id = invoice_data.get("viaje_id")

        from app.models.models import Client as ClientModel, ReceivableInvoice

        cliente = self.db.query(ClientModel).filter(ClientModel.id == client_id).first()
        if not cliente:
            raise HTTPException(status_code=404, detail="Cliente no encontrado.")

        conceptos_array = invoice_data.get("conceptos", [])
        if conceptos_array and len(conceptos_array) > 0:
            concepto_texto = conceptos_array[0].get("descripcion", "SERVICIOS")
            clave_sat = conceptos_array[0].get("claveProdServ") or "78121601"
        else:
            concepto_texto = invoice_data.get("concepto", "SERVICIOS")
            clave_sat = invoice_data.get("sat_clave_servicio", "84111506")

        rfc_cliente = (cliente.rfc or "XAXX010101000").strip().upper()
        if rfc_cliente in ["XAXX010101000", "XEXX010101000"]:
            cp_cliente = str(self.emisor_cp).strip()
            regimen_cliente = "616"
            uso_cfdi = "S01"
        else:
            cp_cliente = str(cliente.codigo_postal_fiscal or "").strip()
            regimen_cliente = str(cliente.regimen_fiscal or "601").strip()
            uso_cfdi = str(cliente.uso_cfdi or "G03").strip()

        if not cp_cliente or len(cp_cliente) != 5:
            raise HTTPException(
                status_code=400,
                detail=f"El cliente '{cliente.razon_social}' no tiene un C.P. fiscal valido.",
            )

        serie = "F"
        folio_num = self._get_y_avanzar_folio(serie)
        folio_interno = f"{serie}-{folio_num}"

        # =========================================================================
        # 🛡️ CERO RECICLAJE DE FOLIOS: REGLA ATÓMICA ABSOLUTA
        # =========================================================================
        factura_duplicada = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.folio_interno == folio_interno)
            .first()
        )
        if factura_duplicada:
            raise HTTPException(
                status_code=409,
                detail=f"El folio {folio_interno} ya existe en el sistema. Prohibido repetir o reciclar folios.",
            )
        # =========================================================================

        subtotal = float(invoice_data.get("subtotal", 0) or 0)
        iva = float(invoice_data.get("iva", 0) or 0)
        retenciones = float(invoice_data.get("retenciones", 0) or 0)
        total = subtotal + iva - retenciones
        conceptos_payload = invoice_data.get("conceptos", [])
        if not conceptos_payload:
            conceptos_payload = [{
                "clave": clave_sat,
                "descripcion": concepto_texto,
                "cantidad": "1.00",
                "unidad": "E48",
                "precio": f"{subtotal:.2f}",
                "importe": f"{subtotal:.2f}",
            }]

        raw_moneda = invoice_data.get("moneda") or getattr(cliente, "moneda", "MXN") or "MXN"
        moneda_limpia = (
            raw_moneda.value if hasattr(raw_moneda, "value") else str(raw_moneda).split(".")[-1]
        ).strip().upper()

        raw_tc = invoice_data.get("tipo_cambio") or invoice_data.get("tc")
        if moneda_limpia == "MXN":
            tc_final = "1"
        else:
            try:
                tc_num = float(raw_tc)
            except (TypeError, ValueError):
                tc_num = 0.0
            if tc_num <= 1.0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Para facturar en {moneda_limpia} es obligatorio enviar un Tipo de Cambio válido mayor a 1 (ej. 20.15).",
                )
            tc_final = f"{tc_num:.4f}".rstrip("0").rstrip(".")

        data = {
            "serie": serie,
            "folio": str(folio_num),
            "folio_interno": folio_interno,
            "fecha": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "subtotal": f"{subtotal:.2f}",
            "iva": f"{iva:.2f}",
            "retenciones": f"{retenciones:.2f}",
            "total": f"{total:.2f}",
            "forma_pago": invoice_data.get("forma_pago") or getattr(cliente, "forma_pago", "99") or "99",
            "metodo_pago": invoice_data.get("metodo_pago") or getattr(cliente, "metodo_pago", "PPD") or "PPD",
            "moneda": moneda_limpia,
            "tc": tc_final,
            "tipo_comprobante": "I",
            "condiciones_pago": f"EN {cliente.dias_credito or 0} DIAS" if (cliente.dias_credito or 0) > 0 else "CONTADO",
            "descripcion_concepto": concepto_texto,
            "concepto": concepto_texto,
            "conceptos": conceptos_payload,
            "rfc_cliente": rfc_cliente,
            "nombre_cliente": cliente.razon_social or "PUBLICO EN GENERAL",
            "cp_cliente": cp_cliente,
            "regimen_cliente": regimen_cliente,
            "uso_cfdi": uso_cfdi,
            "tipo_relacion": invoice_data.get("tipo_relacion", "04")
        }

        dias_credito = cliente.dias_credito or 0
        from datetime import date, timedelta
        from decimal import Decimal

        factura = ReceivableInvoice(
            client_id=cliente.id,
            sub_client_id=invoice_data.get("sub_client_id"),
            folio_interno=folio_interno,
            viaje_id=viaje_id,
            uuid_relacionado=uuid_relacionado,
            uuid=None,
            is_nominal=False,
            status_sat="PROCESANDO",
            estatus="pendiente",
            concepto=concepto_texto,
            monto_total=Decimal(str(total)),
            saldo_pendiente=Decimal(str(total)),
            subtotal=Decimal(str(subtotal)),
            iva=Decimal(str(iva)),
            retenciones=Decimal(str(retenciones)),
            moneda=data["moneda"],
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=dias_credito),
            metodo_pago=data["metodo_pago"],
            forma_pago=data["forma_pago"],
            tipo_comprobante="I",
        )
        self.db.add(factura)
        self.db.commit()
        self.db.refresh(factura)

        try:
            resultado_pac = self._importar_factura_libre_ws(
                data, relacion_uuid=uuid_relacionado, factura_db=factura
            )

            if getattr(resultado_pac, "serie", None) and getattr(
                resultado_pac, "folio", None
            ):
                factura.folio_interno = f"{resultado_pac.serie}-{resultado_pac.folio}"

            factura.uuid = resultado_pac.uuid
            factura.status_sat = "TIMBRADA"
            if factura.uuid:
                factura.pdf_url = f"/api/sat/invoice/{factura.uuid}/pdf"
                factura.xml_url = f"/api/sat/invoice/{factura.uuid}/xml"

            self.db.commit()
            self.db.refresh(factura)
            return factura

        except Exception as e:
            if is_pac_timeout_error(e):
                self._marcar_timbrado_pendiente(factura, e, data, uuid_relacionado)
                raise HTTPException(
                    status_code=202,
                    detail="El PAC tardó en responder. La factura quedó en PENDIENTE_TIMBRADO para conciliación.",
                )
            factura.status_sat = "ERROR_SAT"
            self.db.commit()
            raise HTTPException(
                status_code=500, detail=f"Fallo el timbrado ante el PAC: {str(e)}"
            )

    def generar_factura_final_relacionada(
        self, invoice_data: ReceivableInvoiceCreate
    ) -> ReceivableInvoice:
        from app.modules.logistics.schemas import SatCfdiPayload

        viaje, cliente, unidad, operador, r1, r2 = self._obtener_datos_completos(
            invoice_data.viaje_id, buscar_tramo_carretera=True
        )
        carta_porte = (
            self.db.query(ReceivableInvoice)
            .filter(
                ReceivableInvoice.viaje_id == viaje.id,
                ReceivableInvoice.is_nominal == True,
                ReceivableInvoice.record_status != "E",
            )
            .order_by(ReceivableInvoice.id.desc())
            .first()
        )

        uuid_relacionado_real = (
            carta_porte.uuid
            if carta_porte
            else getattr(invoice_data, "uuid_relacionado", None)
        )
        raw_data = self._build_dict_from_models(
            viaje,
            cliente,
            unidad,
            operador,
            r1,
            r2,
            is_nominal=False,
            ocultar_montos=False,
            folio_forzado=getattr(invoice_data, "folio_forzado", None),
        )

        try:
            validador = SatCfdiPayload(**raw_data)
            data = {**raw_data, **validador.model_dump()}

            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            if raw_data.get("rfc_cliente"):
                data["rfc_cliente"] = raw_data["rfc_cliente"]
            if raw_data.get("nombre_cliente"):
                data["nombre_cliente"] = raw_data["nombre_cliente"]

        except ValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Validación Carta Porte Relacionada fallida: {e.errors()[0]['msg']}",
            )

        monto_total = Decimal(str(_clean_float(data["total"])))
        dias_credito = getattr(cliente, "dias_credito", 0) if cliente else 0

        factura = (
            self.db.query(ReceivableInvoice)
            .filter(
                ReceivableInvoice.viaje_id == viaje.id,
                ReceivableInvoice.is_nominal == False,
                ReceivableInvoice.uuid.is_(None),
                ReceivableInvoice.record_status != "E",
            )
            .order_by(ReceivableInvoice.id.desc())
            .first()
        )

        if factura:
            if factura.status_sat in ["PROCESANDO", "PENDIENTE_TIMBRADO"]:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"La factura {factura.folio_interno} ya está en proceso de timbrado o pendiente. "
                        "Por favor NO dé doble clic y espere la respuesta del sistema."
                    ),
                )
            factura.status_sat = "PROCESANDO"
            factura.uuid_relacionado = uuid_relacionado_real
            factura.concepto = str(data["descripcion_concepto"])[:255]
            factura.monto_total = monto_total
            factura.subtotal = Decimal(str(_clean_float(data["subtotal"])))
            factura.iva = Decimal(str(_clean_float(data["iva"])))
            factura.retenciones = Decimal(str(_clean_float(data["retenciones"])))
        else:
            factura = ReceivableInvoice(
                client_id=viaje.client_id,
                folio_interno=data.get("folio_interno"),
                sub_client_id=viaje.sub_client_id,
                viaje_id=viaje.id,
                uuid=None,
                uuid_relacionado=uuid_relacionado_real,
                is_nominal=False,
                status_sat="PROCESANDO",
                estatus="pendiente",
                concepto=str(data["descripcion_concepto"])[:255],
                monto_total=monto_total,
                saldo_pendiente=monto_total,
                subtotal=Decimal(str(_clean_float(data["subtotal"]))),
                iva=Decimal(str(_clean_float(data["iva"]))),
                retenciones=Decimal(str(_clean_float(data["retenciones"]))),
                moneda=data.get("moneda", "MXN"),
                fecha_emision=date.today(),
                fecha_vencimiento=date.today() + timedelta(days=dias_credito),
                metodo_pago=data.get("metodo_pago", "PPD"),
                forma_pago=data.get("forma_pago", "99"),
                tipo_comprobante="I",
            )
            self.db.add(factura)

        self.db.flush()

        if carta_porte:
            carta_porte.factura_padre_id = factura.id
            self.db.add(carta_porte)

        self.db.commit()
        self.db.refresh(factura)

        try:
            resultado_pac = self._importar_comprobante_ws(
                data, relacion_uuid=uuid_relacionado_real, factura_db=factura
            )
            uuid_generado = getattr(resultado_pac, "uuid", None)

            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                factura.folio_interno = f"{serie_real}-{folio_real}"

            factura.uuid = uuid_generado
            factura.status_sat = "TIMBRADA"
            if uuid_generado:
                factura.pdf_url = f"/api/sat/invoice/{uuid_generado}/pdf"
                factura.xml_url = f"/api/sat/invoice/{uuid_generado}/xml"
                viaje.uuid_fiscal = uuid_generado
                viaje.estatus = "facturado"

            self.db.commit()
            self.db.refresh(factura)
            return factura
        except Exception as e:
            if is_pac_timeout_error(e):
                self._marcar_timbrado_pendiente(factura, e, data, uuid_relacionado_real)
                raise HTTPException(
                    status_code=202,
                    detail=(
                        "El PAC tardó en responder. La factura quedó en PENDIENTE_TIMBRADO "
                        "para conciliación/reintento; no se marcó como error definitivo."
                    ),
                )
            factura.status_sat = "ERROR_SAT"
            self.db.commit()
            raise HTTPException(
                status_code=500, detail=f"Error timbrando factura final en BD: {str(e)}"
            )

    def _importar_factura_libre_ws(
        self,
        data: dict,
        relacion_uuid: str = None,
        factura_db: Optional[ReceivableInvoice] = None,
    ):
        logger.info("Generando XML Factura Libre y enviando al PAC...")

        # Sincronización de CP Genérico
        rfc_final_xml = str(data.get("rfc_cliente", "")).strip().upper()
        if rfc_final_xml in ["XAXX010101000", "XEXX010101000"]:
            data["cp_cliente"] = str(self.emisor_cp).strip()
            data["regimen_cliente"] = "616"
            data["uso_cfdi"] = "S01"

        xml_base = self._armar_xml_libre_sin_sello(data, relacion_uuid)

        with open(self.path_cer, "rb") as f:
            cer_data = f.read()
            cert = x509.load_der_x509_certificate(cer_data, default_backend())
            cert_b64 = base64.b64encode(cer_data).decode("utf-8").replace("\n", "")
            sn_hex = format(cert.serial_number, "x")
            no_certificado = "".join([sn_hex[i] for i in range(1, len(sn_hex), 2)])
            data["cert_emisor"] = no_certificado

        xml_con_cert = xml_base.replace(
            "<cfdi:Comprobante",
            f'<cfdi:Comprobante NoCertificado="{no_certificado}" Certificado="{cert_b64}"',
        )
        sello_b64, cadena_original = self._generar_sello_xslt(
            xml_con_cert.encode("utf-8")
        )
        xml_sellado = xml_con_cert.replace(
            "<cfdi:Comprobante", f'<cfdi:Comprobante Sello="{sello_b64}"'
        )

        try:
            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)

            # --- INICIO DE LOGS AÑADIDOS ---
            logger.debug("======================================================")
            logger.debug("⬆️ [SAT/PAC] ENVIANDO PETICIÓN TIMBRADO FACTURA LIBRE ⬆️")
            logger.debug(f"XML Sellado (Payload): \n{xml_sellado}")
            logger.debug("======================================================")

            result = client_zeep.service.timbrar(
                self.pac_user, self.pac_pass, xml_sellado.encode("utf-8"), False
            )

            logger.debug("======================================================")
            logger.debug("⬇️ [SAT/PAC] RESPUESTA RECIBIDA FACTURA LIBRE ⬇️")
            logger.debug(
                f"Status General PAC: {getattr(result, 'status', 'N/A')} | Mensaje: {getattr(result, 'mensaje', 'N/A')}"
            )

            if self.history.last_received:
                raw_response = etree.tostring(
                    self.history.last_received["envelope"], pretty_print=True
                ).decode()
                logger.debug(f"SOAP Response RAW: \n{raw_response}")
            logger.debug("======================================================")
            # --- FIN DE LOGS AÑADIDOS ---

            if int(getattr(result, "status", 0)) != 200:
                raise ValueError(f"Error PAC: {result.mensaje}")

            res_sat = result.resultados[0]
            if int(getattr(res_sat, "status", 0)) != 200:
                raise ValueError(f"Error SAT: {res_sat.mensaje}")

            uuid_timbrado = res_sat.uuid
            raw_cfdi = res_sat.cfdiTimbrado
            cfdi_bytes = (
                raw_cfdi.encode("utf-8") if isinstance(raw_cfdi, str) else raw_cfdi
            )

            self._guardar_xml_disco(cfdi_bytes, uuid_timbrado)
            root = etree.fromstring(cfdi_bytes)

            if factura_db is not None:
                s_real = root.get("Serie")
                f_real = root.get("Folio")
                if s_real and f_real:
                    factura_db.folio_interno = f"{s_real}-{f_real}"
                factura_db.uuid = uuid_timbrado
                factura_db.status_sat = "TIMBRADA"
                factura_db.pdf_url = f"/api/sat/invoice/{uuid_timbrado}/pdf"
                factura_db.xml_url = f"/api/sat/invoice/{uuid_timbrado}/xml"
                self.db.commit()

            try:
                ns = {
                    "cfdi": "http://www.sat.gob.mx/cfd/4",
                    "tfd": "http://www.sat.gob.mx/TimbreFiscalDigital",
                }
                tfd_node = root.xpath("//tfd:TimbreFiscalDigital", namespaces=ns)[0]
                s_sat = tfd_node.get("SelloSAT", "0000")
                c_sat = tfd_node.get("NoCertificadoSAT", "0000")
                s_emi = root.xpath("//cfdi:Comprobante/@Sello", namespaces=ns)[0]
                data["fecha_sat_con_hora"] = tfd_node.get("FechaTimbrado")
                cadena_original_tfd = f"||{tfd_node.get('Version', '1.1')}|{uuid_timbrado}|{tfd_node.get('FechaTimbrado')}|{tfd_node.get('RfcProvCertif')}|{tfd_node.get('SelloCFD')}|{c_sat}||"

                total_float = _clean_float(data.get("total", 0))
                importe_letra = formatear_importe_letra(
                    total_float, data.get("moneda", "MXN")
                )

                qr_string = f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx?id={uuid_timbrado}&re={self.emisor_rfc}&rr={data.get('rfc_cliente', '')}&tt={total_float:.2f}&fe={s_emi[-8:]}"
                qr = qrcode.QRCode(version=1, box_size=10, border=2)
                qr.add_data(qr_string)
                qr.make(fit=True)
                buffer = BytesIO()
                qr.make_image(fill_color="black", back_color="white").save(
                    buffer, format="PNG"
                )

                self._generar_pdf_con_diseno(
                    data,
                    uuid_timbrado,
                    buffer.getvalue(),
                    s_sat,
                    s_emi,
                    c_sat,
                    cadena_original_tfd,
                    importe_letra,
                )
            except Exception as pdf_err:
                logger.error(f"Error generando PDF Factura Libre: {pdf_err}")

            class PACResult:
                pass

            ret = PACResult()
            ret.uuid = uuid_timbrado
            try:
                ret.serie = root.get("Serie")
                ret.folio = root.get("Folio")
            except Exception:
                ret.serie = None
                ret.folio = None

            return ret

        except Exception as e:
            logger.error(f"Error comunicacion PAC Factura Libre: {e}")
            raise e
    
   

    def _resolver_motivo_cancelacion(
        self,
        factura: ReceivableInvoice,
        motivo_solicitado: str = "02",
        uuid_sustituto_solicitado: str = None,
    ) -> tuple[str, Optional[str]]:
        """
        Resuelve de forma segura el motivo SAT (01 vs 02) y el UUID sustituto:
        - Si viene refacturación explícita (motivo="01" + uuid_sustituto válido) -> ("01", uuid_sustituto)
        - Si existe en BD una factura REAL VIGENTE con uuid_relacionado == factura.uuid -> ("01", factura_real.uuid)
        - Si no existe coincidencia vigente -> ("02", None)
        """
        from sqlalchemy import func

        estatus_vigentes = ("TIMBRADA", "TIMBRADO", "VIGENTE")
        uuid_actual = (factura.uuid or "").strip().upper()
        sustituto_param = (uuid_sustituto_solicitado or "").strip() or None
        monto = Decimal(str(factura.monto_total or 0))
        es_carta_porte_nominal = bool(factura.is_nominal) or monto <= Decimal("1.12")

        # 1. Respetar refacturación explícita (ej. /stamp/free-invoice, /stamp/one-shot, /stamp-real)
        if motivo_solicitado == "01" and sustituto_param and sustituto_param.upper() != uuid_actual:
            logger.info(
                f"[MOTIVO 01 EXPLÍCITO] CFDI {factura.folio_interno} sustituido por UUID: {sustituto_param}."
            )
            return "01", sustituto_param

        # 2. Buscar en BD una factura REAL VIGENTE que relacione a este UUID (Relación 04)
        factura_sustituta = (
            self.db.query(ReceivableInvoice)
            .filter(
                func.upper(func.trim(ReceivableInvoice.uuid_relacionado)) == uuid_actual,
                ReceivableInvoice.is_nominal == False,
                ReceivableInvoice.record_status != "E",
                ReceivableInvoice.status_sat.in_(estatus_vigentes),
                ReceivableInvoice.uuid.isnot(None),
                ReceivableInvoice.id != factura.id,
            )
            .order_by(ReceivableInvoice.id.desc())
            .first()
        )

        if factura_sustituta and factura_sustituta.uuid:
            uuid_real = factura_sustituta.uuid.strip()
            if uuid_real.upper() != uuid_actual:
                logger.info(
                    f"[AUTO-MOTIVO 01] CFDI {factura.folio_interno} ({'CP Nominal' if es_carta_porte_nominal else 'Factura'}) "
                    f"sustituido por {factura_sustituta.folio_interno} (UUID: {uuid_real})."
                )
                return "01", uuid_real

        # 3. Sin coincidencia vigente en BD -> siempre Motivo 02 sin sustituto
        logger.info(
            f"[AUTO-MOTIVO 02] Sin factura sustituta vigente para {factura.folio_interno}. Se cancelará con Motivo 02."
        )
        return "02", None

   
    def cancelar_factura_sat(
        self, invoice_id: int, motivo: str = "02", uuid_sustituto: str = None
    ):
        """
        Método inteligente para cancelar un CFDI en el SAT.
        Incluye validación Multi-CP, Anti-Error 621 (Solución Factible),
        candado si existen Notas de Crédito vigentes y protección de Rollback.
        """
        from app.models.models import (
            ReceivableInvoice,
            ReceivableCreditNote,
            RecordStatus,
            AuditLog,
        )
        from datetime import datetime

        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == invoice_id)
            .first()
        )

        if not factura or not factura.uuid:
            raise ValueError("Factura no encontrada o no tiene UUID timbrado.")

        ncs_vivas = (
            self.db.query(ReceivableCreditNote)
            .filter(
                ReceivableCreditNote.invoice_id == factura.id,
                ReceivableCreditNote.record_status != RecordStatus.ELIMINADO,
                ReceivableCreditNote.status_sat.in_(
                    ["TIMBRADA", "TIMBRADO", "VIGENTE", "PROCESO_CANCELACION"]
                ),
            )
            .all()
        )
        if ncs_vivas:
            folios_nc = ", ".join([n.folio_interno for n in ncs_vivas])
            raise ValueError(
                f"Bloqueo Fiscal: Esta factura tiene Notas de Crédito vigentes ({folios_nc}). "
                "Cancela primero la Nota de Crédito ante el SAT."
            )

        motivo_final, uuid_sustituto_final = self._resolver_motivo_cancelacion(
            factura=factura,
            motivo_solicitado=motivo,
            uuid_sustituto_solicitado=uuid_sustituto,
        )

        logger.info(
            f"Iniciando CANCELACIÓN SAT del UUID: {factura.uuid} con Motivo: {motivo_final}"
        )

        try:
            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)

            with open(self.path_cer, "rb") as f_cer:
                cer_bytes = f_cer.read()
            with open(self.path_key, "rb") as f_key:
                key_bytes = f_key.read()

            sustituto_str = uuid_sustituto_final if uuid_sustituto_final else ""
            uuid_formateado_sat = (
                f"{factura.uuid.strip()}|{motivo_final}|{sustituto_str}"
            )
            uuids_array = [uuid_formateado_sat]

            resultado = client_zeep.service.cancelar(
                usuario=self.pac_user,
                password=self.pac_pass,
                uuids=uuids_array,
                derCertCSD=cer_bytes,
                derKeyCSD=key_bytes,
                contrasenaCSD=self.key_password,
            )

            if int(getattr(resultado, "status", 0)) not in [200, 201, 202]:
                raise Exception(f"Rechazo del PAC: {resultado.mensaje}")

            res_sat = resultado.resultados[0]
            codigo_sat = int(getattr(res_sat, "status", 0))
            mensaje_sat = str(getattr(res_sat, "mensaje", "")).lower()

            if codigo_sat not in [201, 202] and "proceso" not in mensaje_sat:
                raise Exception(f"Rechazo del SAT ({codigo_sat}): {res_sat.mensaje}")

            if codigo_sat == 201 or "proceso" in mensaje_sat:
                factura.status_sat = "PROCESO_CANCELACION"
                factura.detalle_sat = (
                    "Esperando validación del SAT o aceptación del Receptor."
                )
            else:
                factura.status_sat = "CANCELADO"
                factura.estatus = "cancelado"
                factura.saldo_pendiente = 0.0
                factura.detalle_sat = "Cancelación aprobada por el SAT."

            factura.motivo_cancelacion = motivo_final
            factura.fecha_cancelacion = datetime.utcnow()
            factura.intentos_cancelacion += 1

            log = AuditLog(
                user_id=None,
                accion=f"Factura {factura.folio_interno} enviada a cancelar al SAT. Estado: {factura.status_sat}",
                tipo_accion="CANCELACION_SAT",
                modulo="CUENTAS_POR_COBRAR",
                detalles=f'{{"uuid": "{factura.uuid}", "motivo_aplicado": "{motivo_final}", "sustituto": "{uuid_sustituto_final}", "pac_msg": "{resultado.mensaje}"}}',
            )
            self.db.add(log)
            self.db.commit()

            return {
                "status": "success",
                "message": f"Operación exitosa: {res_sat.mensaje}",
                "uuid": factura.uuid,
            }

        except Exception as e:
            error_msg = str(e).lower()

            if is_pac_timeout_error(e):
                factura.status_sat = "PENDIENTE_CANCELAR_SAT"
                factura.estatus = "pendiente"
                factura.saldo_pendiente = factura.monto_total
                factura.detalle_sat = "Timeout esperando respuesta del PAC. La cancelación quedó pendiente de reintento/verificación."
                factura.motivo_cancelacion = motivo_final
                factura.intentos_cancelacion += 1
                register_sat_retry(
                    self.db,
                    invoice=factura,
                    operation_type="cancelacion",
                    source_service=self.__class__.__name__,
                    error=e,
                    payload={
                        "invoice_id": factura.id,
                        "uuid": factura.uuid,
                        "motivo": motivo_final,
                        "uuid_sustituto": uuid_sustituto_final,
                    },
                    http_status=202,
                )
                self.db.commit()
                raise HTTPException(
                    status_code=202,
                    detail="El PAC tardó en responder. La cancelación quedó pendiente y será reintentada.",
                )

            if (
                "previamente cancelado" in error_msg
                or "ya se encuentra cancelado" in error_msg
            ):
                factura.status_sat = "CANCELADO"
                factura.estatus = "cancelado"
                factura.saldo_pendiente = 0.0
                factura.detalle_sat = (
                    "El SAT confirmó que la factura ya estaba previamente cancelada."
                )
                self.db.commit()
                return {
                    "status": "success",
                    "message": "Previamente cancelada en el SAT.",
                    "uuid": factura.uuid,
                }

            elif "500" in error_msg or "tardado demasiado" in error_msg:
                factura.status_sat = "PENDIENTE_CANCELAR_SAT"
                factura.estatus = "pendiente"
                factura.saldo_pendiente = factura.monto_total
                factura.detalle_sat = "Error 500/timeout: cancelación pendiente de reintento/verificación."
                factura.intentos_cancelacion += 1
                register_sat_retry(
                    self.db,
                    invoice=factura,
                    operation_type="cancelacion",
                    source_service=self.__class__.__name__,
                    error=e,
                    payload={
                        "invoice_id": factura.id,
                        "uuid": factura.uuid,
                        "motivo": motivo_final,
                        "uuid_sustituto": uuid_sustituto_final,
                    },
                    http_status=202,
                )
                self.db.commit()
                raise HTTPException(
                    status_code=202,
                    detail="El servidor del SAT/PAC tardó demasiado. La cancelación quedó pendiente y será reintentada.",
                )

            elif "305" in error_msg or "validez del certificado" in error_msg:
                factura.status_sat = "TIMBRADA"
                factura.estatus = "pendiente"
                factura.saldo_pendiente = factura.monto_total
                factura.detalle_sat = "Error 305: Problema criptográfico. El certificado no coincide con la fecha del certificado."
                factura.intentos_cancelacion += 1
                self.db.commit()
                raise Exception(
                    "El SAT bloqueó la cancelación por un problema de fechas en el certificado (Error 305). Debe cancelar manualmente en el portal del SAT."
                )

            else:
                factura.status_sat = "TIMBRADA"
                factura.estatus = "pendiente"
                factura.saldo_pendiente = factura.monto_total
                factura.detalle_sat = f"Rechazo: {str(e)}"
                factura.intentos_cancelacion += 1
                self.db.commit()
                raise Exception(
                    f"Cancelación rechazada por el SAT o el Proveedor: {str(e)}"
                )


    def procesar_cancelaciones_pendientes(self):
        facturas_pendientes = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.status_sat == "PENDIENTE_CANCELAR_SAT")
            .all()
        )
        if not facturas_pendientes:
            return {"mensaje": "Sin pendientes", "procesadas": 0, "resultados": []}

        resultados = []
        for factura in facturas_pendientes:
            try:
                self.cancelar_factura_sat(
                    invoice_id=factura.id,
                    motivo=factura.motivo_cancelacion or "02",
                    uuid_sustituto=None,
                )
                self.db.refresh(factura)
                resultados.append(
                    {
                        "id": factura.id,
                        "uuid": factura.uuid,
                        "nuevo_status": factura.status_sat,
                    }
                )
            except Exception as e:
                resultados.append(
                    {
                        "id": factura.id,
                        "uuid": factura.uuid,
                        "nuevo_status": f"Error: {str(e)}",
                    }
                )

        return {
            "mensaje": "Proceso completado",
            "procesadas": len(facturas_pendientes),
            "resultados": resultados,
        }

    def procesar_sat_retry_queue(self, limit: int = 10):
        now = datetime.utcnow()
        pendientes = (
            self.db.query(SatRetryQueue)
            .filter(
                SatRetryQueue.status == "PENDIENTE",
                SatRetryQueue.attempts < SatRetryQueue.max_attempts,
                or_(
                    SatRetryQueue.next_attempt_at.is_(None),
                    SatRetryQueue.next_attempt_at <= now,
                ),
            )
            .order_by(SatRetryQueue.next_attempt_at.asc().nullsfirst())
            .limit(limit)
            .all()
        )

        resultados = []
        for item in pendientes:
            item.status = "REINTENTANDO"
            item.locked_at = now
            item.last_attempt_at = now
            self.db.commit()

            factura = (
                self.db.query(ReceivableInvoice)
                .filter(ReceivableInvoice.id == item.invoice_id)
                .first()
            )

            if not factura:
                item.status = "ERROR"
                item.last_error = "Factura ya no existe."
                item.resolved_at = datetime.utcnow()
                self.db.commit()
                resultados.append({"id": item.id, "status": item.status})
                continue

            try:
                if item.document_type == "rep":
                    from app.integrations.sat.payment_service import (
                        PaymentComplementService,
                    )

                    payload = item.request_payload or {}
                    payment_id = item.payment_id or payload.get("payment_id")
                    if not payment_id:
                        raise ValueError("No hay payment_id para reintentar REP.")

                    payment_service = PaymentComplementService(self.db)
                    if item.operation_type == "timbrado_pago":
                        item.status = "CONCILIACION_REQUERIDA"
                        item.locked_at = None
                        item.next_attempt_at = None
                        item.last_error = (
                            "Timeout previo de timbrado REP. No se reintenta automaticamente "
                            "porque el PAC pudo haber generado el complemento; primero debe conciliarse."
                        )
                        self.db.commit()
                        resultados.append(
                            {
                                "id": item.id,
                                "invoice_id": item.invoice_id,
                                "payment_id": item.payment_id,
                                "document_type": item.document_type,
                                "operation_type": item.operation_type,
                                "status": item.status,
                                "message": "Requiere conciliacion antes de reintentar timbrado.",
                            }
                        )
                        continue
                    elif item.operation_type == "cancelacion_pago":
                        payment_service.cancelar_pago_sat(
                            payment_id=payment_id,
                            motivo=payload.get("motivo") or "02",
                            uuid_sustituto=payload.get("uuid_sustituto"),
                        )
                    else:
                        raise ValueError(
                            f"Tipo de operación REP no soportado: {item.operation_type}"
                        )

                elif item.operation_type == "cancelacion":
                    payload = item.request_payload or {}
                    self.cancelar_factura_sat(
                        invoice_id=factura.id,
                        motivo=payload.get("motivo")
                        or factura.motivo_cancelacion
                        or "02",
                        uuid_sustituto=payload.get("uuid_sustituto"),
                    )
                    self.db.refresh(factura)

                elif item.operation_type == "timbrado":
                    item.status = "CONCILIACION_REQUERIDA"
                    item.locked_at = None
                    item.next_attempt_at = None
                    item.last_error = (
                        "Timeout previo de timbrado CFDI. No se reintenta automaticamente "
                        "porque el PAC pudo haber generado el timbre; primero debe conciliarse."
                    )
                    factura.detalle_sat = (
                        "Timbrado pendiente por timeout. Requiere conciliación con PAC/SAT "
                        "antes de reintentar para evitar duplicidad."
                    )
                    self.db.commit()
                    resultados.append(
                        {
                            "id": item.id,
                            "invoice_id": item.invoice_id,
                            "payment_id": item.payment_id,
                            "document_type": item.document_type,
                            "operation_type": item.operation_type,
                            "status": item.status,
                            "message": "Requiere conciliacion antes de reintentar timbrado.",
                        }
                    )
                    continue

                else:
                    raise ValueError(
                        f"Tipo de operación no soportado: {item.operation_type}"
                    )

                item.status = "RESUELTO"
                item.resolved_at = datetime.utcnow()
                item.locked_at = None
                item.last_error = None
                self.db.commit()
                resultados.append(
                    {
                        "id": item.id,
                        "invoice_id": item.invoice_id,
                        "payment_id": item.payment_id,
                        "document_type": item.document_type,
                        "operation_type": item.operation_type,
                        "status": item.status,
                    }
                )

            except Exception as e:
                item.status = (
                    "PENDIENTE" if item.attempts < item.max_attempts else "ERROR"
                )
                item.attempts = (item.attempts or 0) + 1
                item.locked_at = None
                item.last_error = str(e)[:4000]
                item.next_attempt_at = datetime.utcnow() + timedelta(
                    minutes=min(60, 5 * max(item.attempts, 1))
                )
                self.db.commit()
                resultados.append(
                    {
                        "id": item.id,
                        "invoice_id": item.invoice_id,
                        "payment_id": item.payment_id,
                        "document_type": item.document_type,
                        "operation_type": item.operation_type,
                        "status": item.status,
                        "error": item.last_error,
                    }
                )

        return {"procesadas": len(pendientes), "resultados": resultados}

    def resolver_timbrado_conciliado(
        self,
        retry_id: int,
        uuid: str,
        pdf_url: str | None = None,
        xml_url: str | None = None,
        notas: str | None = None,
    ):
        uuid = (uuid or "").strip().upper()
        if not uuid:
            raise HTTPException(status_code=400, detail="UUID requerido.")

        item = self.db.query(SatRetryQueue).filter(SatRetryQueue.id == retry_id).first()
        if not item:
            raise HTTPException(
                status_code=404, detail="Registro de cola no encontrado."
            )

        if item.operation_type not in {"timbrado", "timbrado_pago"}:
            raise HTTPException(
                status_code=400,
                detail="Solo se pueden conciliar timeouts de timbrado.",
            )

        pdf_url = pdf_url or f"/api/sat/invoice/{uuid}/pdf"
        xml_url = xml_url or f"/api/sat/invoice/{uuid}/xml"

        if item.document_type == "rep":
            payment_id = item.payment_id or (item.request_payload or {}).get(
                "payment_id"
            )
            pago = (
                self.db.query(ReceivableInvoicePayment)
                .filter(ReceivableInvoicePayment.id == payment_id)
                .first()
            )
            if not pago:
                raise HTTPException(status_code=404, detail="Pago REP no encontrado.")

            duplicado = (
                self.db.query(ReceivableInvoicePayment)
                .filter(
                    ReceivableInvoicePayment.id != pago.id,
                    ReceivableInvoicePayment.complemento_uuid == uuid,
                )
                .first()
            )
            if duplicado:
                raise HTTPException(
                    status_code=409,
                    detail=f"El UUID ya está ligado al pago {duplicado.id}.",
                )

            pago.complemento_uuid = uuid
            pago.comprobante_url = pdf_url
            pago.estatus = "ACTIVO"
            pago.detalle_sat = (
                notas or "REP conciliado contra respuesta tardía del PAC."
            )

            if not pago.folio_complemento:
                pago.folio_complemento = f"COM-{pago.id + 5000}"

            self._upsert_payment_document_history(pago.id, "xml", uuid, xml_url)
            self._upsert_payment_document_history(pago.id, "pdf", uuid, pdf_url)

        else:
            factura = (
                self.db.query(ReceivableInvoice)
                .filter(ReceivableInvoice.id == item.invoice_id)
                .first()
            )
            if not factura:
                raise HTTPException(status_code=404, detail="Factura no encontrada.")

            duplicado = (
                self.db.query(ReceivableInvoice)
                .filter(
                    ReceivableInvoice.id != factura.id,
                    ReceivableInvoice.uuid == uuid,
                    ReceivableInvoice.record_status != "E",
                )
                .first()
            )
            if duplicado:
                raise HTTPException(
                    status_code=409,
                    detail=f"El UUID ya está ligado a la factura {duplicado.folio_interno or duplicado.id}.",
                )

            factura.uuid = uuid
            factura.status_sat = "TIMBRADA"
            factura.detalle_sat = (
                notas or "CFDI conciliado contra respuesta tardía del PAC."
            )
            factura.pdf_url = pdf_url
            factura.xml_url = xml_url
            if factura.trip:
                factura.trip.uuid_fiscal = uuid
                factura.trip.estatus = "facturado"

            self._upsert_invoice_document_history(factura.id, "xml", uuid, xml_url)
            self._upsert_invoice_document_history(factura.id, "pdf", uuid, pdf_url)

        item.uuid = uuid
        item.status = "RESUELTO"
        item.locked_at = None
        item.next_attempt_at = None
        item.resolved_at = datetime.utcnow()
        item.last_error = notas or "Conciliado manualmente con UUID generado por PAC."
        self.db.commit()

        return {
            "status": "success",
            "message": "Timbrado conciliado sin reintentar.",
            "retry_id": item.id,
            "document_type": item.document_type,
            "invoice_id": item.invoice_id,
            "payment_id": item.payment_id,
            "uuid": uuid,
        }

    def _upsert_invoice_document_history(
        self, invoice_id: int, document_type: str, uuid: str, file_url: str
    ):
        existing = (
            self.db.query(ReceivableInvoiceDocumentHistory)
            .filter(
                ReceivableInvoiceDocumentHistory.invoice_id == invoice_id,
                ReceivableInvoiceDocumentHistory.document_type == document_type,
                ReceivableInvoiceDocumentHistory.file_url == file_url,
            )
            .first()
        )
        if existing:
            existing.is_active = True
            return existing

        row = ReceivableInvoiceDocumentHistory(
            invoice_id=invoice_id,
            document_type=document_type,
            filename=f"{uuid}.{document_type}",
            file_url=file_url,
            is_active=True,
        )
        self.db.add(row)
        return row

    def _upsert_payment_document_history(
        self, payment_id: int, document_type: str, uuid: str, file_url: str
    ):
        existing = (
            self.db.query(ReceivablePaymentDocumentHistory)
            .filter(
                ReceivablePaymentDocumentHistory.payment_id == payment_id,
                ReceivablePaymentDocumentHistory.document_type == document_type,
                ReceivablePaymentDocumentHistory.file_url == file_url,
            )
            .first()
        )
        if existing:
            existing.is_active = True
            return existing

        row = ReceivablePaymentDocumentHistory(
            payment_id=payment_id,
            document_type=document_type,
            filename=f"{uuid}.{document_type}",
            file_url=file_url,
            is_active=True,
        )
        self.db.add(row)
        return row

    def consultar_estatus_sat(self, uuid: str) -> dict:
        """
        Consulta el estado real de un CFDI directamente en los servidores del SAT.
        Se conecta al Web Service público (ConsultaCFDIService), por lo que es gratuito
        y no consume timbres del PAC.
        """
        from app.models.models import ReceivableInvoice
        from zeep import Client

        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.uuid == uuid)
            .first()
        )

        if not factura:
            return {
                "estado": "Desconocido",
                "mensaje": "Factura no encontrada en BD local.",
            }

        cliente = factura.client
        rfc_emisor = self.emisor_rfc
        rfc_receptor = cliente.rfc if cliente else "XAXX010101000"
        total = float(factura.monto_total or 0.0)

        expresion = f"?re={rfc_emisor}&rr={rfc_receptor}&tt={total:.2f}&id={uuid}"

        try:
            sat_wsdl = "https://consultaqr.facturaelectronica.sat.gob.mx/ConsultaCFDIService.svc?wsdl"
            cliente_sat = Client(sat_wsdl)
            respuesta = cliente_sat.service.Consulta(expresionImpresa=expresion)
            estado_real = getattr(respuesta, "Estado", "Desconocido")

            return {
                "estado": estado_real,
                "codigo": getattr(respuesta, "CodigoEstatus", ""),
                "es_cancelable": getattr(respuesta, "EsCancelable", ""),
            }

        except Exception as e:
            logger.error(
                f"Error al consultar el estatus directo en el SAT para {uuid}: {e}"
            )
            return {"estado": "Desconocido", "error": str(e)}


    def conciliar_factura_con_xml_pac(self, invoice_id: int, cfdi_bytes: bytes) -> dict:
        """
        Concilia una factura PROVISIONAL / PROCESANDO / PENDIENTE_TIMBRADO / ERROR_SAT
        a partir del XML oficial timbrado por el PAC, guardando el XML, actualizando BD/viaje
        y generando su PDF corporativo.
        """
        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not factura:
            raise HTTPException(status_code=404, detail="Factura no encontrada.")

        try:
            parser = etree.XMLParser(
                load_dtd=False, no_network=True, resolve_entities=False
            )
            root = etree.fromstring(cfdi_bytes, parser=parser)
        except Exception:
            raise HTTPException(
                status_code=400, detail="El archivo subido no es un XML CFDI válido."
            )

        ns = {
            "cfdi": "http://www.sat.gob.mx/cfd/4",
            "tfd": "http://www.sat.gob.mx/TimbreFiscalDigital",
        }
        tfd_nodes = root.xpath("//tfd:TimbreFiscalDigital", namespaces=ns)
        if not tfd_nodes or not tfd_nodes[0].get("UUID"):
            raise HTTPException(
                status_code=400,
                detail="El XML no contiene el nodo TimbreFiscalDigital (UUID) del SAT.",
            )

        uuid_xml = tfd_nodes[0].get("UUID").strip().upper()

        emisor_nodes = root.xpath("//cfdi:Emisor/@Rfc", namespaces=ns)
        emisor_xml = (emisor_nodes[0] if emisor_nodes else "").strip().upper()
        if emisor_xml != self.emisor_rfc.strip().upper():
            raise HTTPException(
                status_code=400,
                detail=f"El RFC Emisor del XML ({emisor_xml}) no coincide con el de la empresa ({self.emisor_rfc}).",
            )

        serie_xml = (root.get("Serie") or "").strip()
        folio_xml = (root.get("Folio") or "").strip()
        folio_compuesto = (
            f"{serie_xml}-{folio_xml}" if serie_xml and folio_xml else folio_xml
        )

        folio_actual = (factura.folio_interno or "").strip()
        es_folio_temporal = (
            not folio_actual
            or folio_actual.startswith("PROVISIONAL")
            or folio_actual.startswith("CXC-TRP-")
        )
        if not es_folio_temporal and folio_compuesto and folio_actual != folio_compuesto:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"El XML pertenece al folio {folio_compuesto}, pero seleccionaste "
                    f"la factura {folio_actual}. Verifica que sea el archivo correcto."
                ),
            )

        receptor_nodes = root.xpath("//cfdi:Receptor/@Rfc", namespaces=ns)
        receptor_xml = (receptor_nodes[0] if receptor_nodes else "").strip().upper()
        rfc_cliente_bd = (
            (factura.client.rfc or "").strip().upper() if factura.client else ""
        )
        if (
            rfc_cliente_bd
            and receptor_xml
            and receptor_xml not in ["XAXX010101000", "XEXX010101000"]
            and rfc_cliente_bd != receptor_xml
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"El RFC Receptor del XML ({receptor_xml}) no coincide con el cliente "
                    f"de la factura ({rfc_cliente_bd})."
                ),
            )

        duplicado = (
            self.db.query(ReceivableInvoice)
            .filter(
                ReceivableInvoice.id != factura.id,
                ReceivableInvoice.uuid == uuid_xml,
                ReceivableInvoice.record_status != "E",
            )
            .first()
        )
        if duplicado:
            raise HTTPException(
                status_code=409,
                detail=f"El UUID {uuid_xml} ya está registrado en la factura {duplicado.folio_interno or duplicado.id}.",
            )

        if es_folio_temporal and folio_compuesto:
            dup_folio = (
                self.db.query(ReceivableInvoice)
                .filter(
                    ReceivableInvoice.id != factura.id,
                    ReceivableInvoice.folio_interno == folio_compuesto,
                )
                .first()
            )
            if not dup_folio:
                factura.folio_interno = folio_compuesto

        rel_nodes = root.xpath(
            "//cfdi:CfdiRelacionados/cfdi:CfdiRelacionado/@UUID", namespaces=ns
        )
        if rel_nodes and not factura.uuid_relacionado:
            factura.uuid_relacionado = rel_nodes[0].strip().upper()

        self._guardar_xml_disco(cfdi_bytes, uuid_xml)

        factura.uuid = uuid_xml
        factura.status_sat = "TIMBRADA"
        factura.detalle_sat = "CFDI conciliado exitosamente desde XML oficial del PAC."
        factura.pdf_url = f"/api/sat/invoice/{uuid_xml}/pdf"
        factura.xml_url = f"/api/sat/invoice/{uuid_xml}/xml"

        if factura.trip and not factura.is_nominal:
            factura_mas_reciente = (
                self.db.query(ReceivableInvoice)
                .filter(
                    ReceivableInvoice.viaje_id == factura.viaje_id,
                    ReceivableInvoice.id > factura.id,
                    ReceivableInvoice.is_nominal == False,
                    ReceivableInvoice.uuid.isnot(None),
                    ReceivableInvoice.record_status != "E",
                )
                .first()
            )
            if not factura_mas_reciente:
                factura.trip.uuid_fiscal = uuid_xml
                factura.trip.estatus = "facturado"

        self._upsert_invoice_document_history(
            factura.id, "xml", uuid_xml, factura.xml_url
        )
        self._upsert_invoice_document_history(
            factura.id, "pdf", uuid_xml, factura.pdf_url
        )

        pendientes_retry = (
            self.db.query(SatRetryQueue)
            .filter(
                SatRetryQueue.invoice_id == factura.id,
                SatRetryQueue.operation_type == "timbrado",
                SatRetryQueue.status != "RESUELTO",
            )
            .all()
        )
        for item in pendientes_retry:
            item.uuid = uuid_xml
            item.status = "RESUELTO"
            item.resolved_at = datetime.utcnow()
            item.locked_at = None
            item.next_attempt_at = None

        self.db.commit()

        pdf_generado = True
        try:
            self.regenerar_pdf_factura(factura.id)
        except Exception as pdf_err:
            pdf_generado = False
            logger.error(
                f"XML conciliado para {factura.folio_interno}, pero falló regenerar PDF: {pdf_err}"
            )

        return {
            "status": "success",
            "message": f"Factura {factura.folio_interno} conciliada exitosamente con UUID {uuid_xml}.",
            "invoice_id": factura.id,
            "folio_interno": factura.folio_interno,
            "uuid": uuid_xml,
            "pdf_url": factura.pdf_url,
            "xml_url": factura.xml_url,
            "pdf_generado": pdf_generado,
        }

    def auto_recuperar_factura_disco(self, invoice_id: int) -> dict:
        """
        Escanea storage/xml_timbrados buscando un XML timbrado que coincida con
        la Serie y Folio de una factura PROVISIONAL y la concilia automáticamente.
        """
        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not factura:
            raise HTTPException(status_code=404, detail="Factura no encontrada.")

        if factura.uuid:
            self.regenerar_pdf_factura(factura.id)
            return {
                "status": "success",
                "message": f"La factura {factura.folio_interno} ya tenía UUID ({factura.uuid}); se regeneró su PDF.",
                "invoice_id": factura.id,
                "folio_interno": factura.folio_interno,
                "uuid": factura.uuid,
                "pdf_url": factura.pdf_url,
                "xml_url": factura.xml_url,
            }

        folio_actual = (factura.folio_interno or "").strip()
        if "-" not in folio_actual:
            raise HTTPException(
                status_code=404,
                detail="La factura no tiene un folio Serie-Número asignado para buscar en disco. Sube el XML descargado del PAC.",
            )

        serie_esp, folio_esp = folio_actual.split("-", 1)
        needle_folio = f'Folio="{folio_esp}"'.encode("utf-8")
        needle_serie = f'Serie="{serie_esp}"'.encode("utf-8")

        archivos_xml = sorted(
            self.storage_dir.glob("*.xml"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        for xml_file in archivos_xml:
            try:
                raw_bytes = xml_file.read_bytes()
                if needle_folio not in raw_bytes or needle_serie not in raw_bytes:
                    continue
                return self.conciliar_factura_con_xml_pac(invoice_id, raw_bytes)
            except HTTPException:
                continue
            except Exception:
                continue

        raise HTTPException(
            status_code=404,
            detail=(
                f"No se encontró el XML de {folio_actual} en el disco del servidor. "
                "Si aparece timbrado en el portal del PAC, súbelo con 'Subir XML del PAC'; "
                "si confirmaste que no existe en el PAC, fuerza el retimbrado."
            ),
        )