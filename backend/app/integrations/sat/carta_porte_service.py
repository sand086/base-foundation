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
from app.integrations.sat.billing_service import formatear_importe_letra

try:
    from num2words import num2words

    HAS_NUM2WORDS = True
    print("✅ [OK] NUM2WORDS ENCONTRADO EN:", sys.executable)
except ImportError as e:
    HAS_NUM2WORDS = False
    print("❌ [ERROR CRÍTICO] NO ENCONTRÉ NUM2WORDS.")

from app.db.database import get_db
from app.modules.logistics.schemas import ReceivableInvoiceCreate, SatCfdiPayload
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
    ReceivableInvoicePayment,
    BankAccount,
)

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
    # Escapa símbolos como &, <, >, " para que no rompan el XML (Evita el Error 500 y rechazos del PAC)
    return html.escape(
        str(val).replace("\n", " ").replace("\r", "").strip(), quote=True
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


class CartaPorteService:
    def __init__(self, db: Session):
        self.db = db
        self.env = os.getenv("ENVIRONMENT", "PROD").upper()
        self.suffix = "_qa" if self.env == "QA" else ""
        logger.info(f"INICIALIZANDO CARTA PORTE SERVICE EN MODO: {self.env}")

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
                detail=f"ERROR INTERNO: El CP de Origen (Emisor) '{self.emisor_cp}' no existe en la base de datos.",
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
        )  # <-- Agregado para eliminar el LEFT JOIN de auditoría

        config_key = f"folio_actual_{serie}"
        secuencia = (
            self.db.query(SystemConfig)
            .filter(SystemConfig.key == config_key)
            .options(
                noload("*")
            )  # <-- FIX: Evita que SQLAlchemy haga el LEFT JOIN con users
            .with_for_update()
            .first()
        )

        if not secuencia:
            # Busca en la BD el folio más alto que ya exista con la serie correspondiente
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
                detail=f"Error Carta Porte: El código postal de destino '{cp_destino_fisico}' NO existe en los catálogos del SAT (tabla SatLocationCode).",
            )

        # =========================================================
        # 🛡️ FIX CP155: Lógica Inteligente de Materiales Peligrosos
        # =========================================================
        clave_mercancia_final = (
            getattr(viaje, "sat_clave_producto", "01010101") or "01010101"
        )
        producto_sat = (
            self.db.query(SatProduct)
            .filter(SatProduct.clave == clave_mercancia_final)
            .first()
        )

        # BLINDAJE 1: El producto DEBE existir. No asumimos defaults.
        if not producto_sat:
            raise HTTPException(
                status_code=400,
                detail=f"Error Catálogo SAT: La clave de producto '{clave_mercancia_final}' no existe en la base de datos local. Por favor sincronice los catálogos.",
            )

        val_db = str(getattr(producto_sat, "es_material_peligroso", "")).strip().lower()

        # BLINDAJE 2: El valor en BD no puede ser nulo o vacío
        if not val_db or val_db in ["none", "null"]:
            raise HTTPException(
                status_code=400,
                detail=f"Error Integridad SAT: La clave '{clave_mercancia_final}' no tiene definida la bandera de Material Peligroso. Debe ser '0', '1' o '0,1'.",
            )

        usuario_marco_peligroso = getattr(viaje, "es_material_peligroso", False)

        # BLINDAJE 3: Evaluación estricta
        if val_db in ["0", "0.0", "no", "false", "f"]:
            catalogo_peligroso = "0"
            es_peligroso_final = False
            if usuario_marco_peligroso:
                raise HTTPException(
                    status_code=400,
                    detail=f"Incongruencia: Marcaste el viaje como material peligroso, pero la clave SAT '{clave_mercancia_final}' dicta que NO lo es ('0').",
                )

        elif val_db in ["1", "1.0", "si", "sí", "true", "t", "yes"]:
            catalogo_peligroso = "1"
            es_peligroso_final = True

        elif val_db == "0,1":
            catalogo_peligroso = "0,1"
            # Solo aquí respetamos la decisión del usuario
            es_peligroso_final = usuario_marco_peligroso

        else:
            raise HTTPException(
                status_code=500,
                detail=f"Valor desconocido '{val_db}' en el catálogo SAT para la clave {clave_mercancia_final}.",
            )

        # Validación de Clave ONU (CP156)
        raw_cve = str(getattr(viaje, "cve_material_peligroso", "") or "").upper()
        match = re.search(r"\b([0-9A-Z]{4})\b", raw_cve)

        if match and catalogo_peligroso != "0" and es_peligroso_final:
            cve_limpia = match.group(1).zfill(4)
        else:
            cve_limpia = ""

        if es_peligroso_final and not cve_limpia:
            raise HTTPException(
                status_code=400,
                detail="Error SAT [CP156]: La carga es material peligroso pero la clave ONU (ej. '1203') es inválida o está vacía.",
            )

        serie_final = serie_forzada or "CP"
        folio_final = (
            folio_forzado if folio_forzado else self._get_y_avanzar_folio(serie_final)
        )
        folio_interno = f"{serie_final}-{folio_final}"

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
            .strip()[:100]
        )
        direccion_destino_real = (
            str(
                getattr(
                    subcliente, "direccion", viaje.destination or "DOMICILIO CONOCIDO"
                )
            )
            .replace("|", "")
            .strip()[:100]
        )

        # =========================================================
        # 🛡️ FIX CFDI40149: Respetamos datos reales del cliente (incluso con '&')
        # =========================================================
        raw_rfc_cli = str(getattr(cliente, "rfc", "") or "").strip().upper()
        rfc_cli_final = raw_rfc_cli if raw_rfc_cli else "XAXX010101000"

        if rfc_cli_final in ["XAXX010101000", "XEXX010101000"]:
            cp_cli_final = str(self.emisor_cp).strip()
            regimen_cli_final = "616"
            uso_cfdi_final = "S01"
        else:
            cp_cli_final = str(getattr(cliente, "codigo_postal_fiscal", "")).strip()
            regimen_cli_final = str(getattr(cliente, "regimen_fiscal", "601")).strip()
            uso_cfdi_final = str(getattr(cliente, "uso_cfdi", "G03")).strip()

            if not cp_cli_final or len(cp_cli_final) != 5:
                raise HTTPException(
                    status_code=400,
                    detail=f"Error Fiscal [CFDI 4.0]: El cliente '{getattr(cliente, 'razon_social', 'N/A')}' no tiene un Código Postal Fiscal de 5 dígitos capturado en el sistema.",
                )

        data_final = {
            "id_ccp": "CCC" + str(uuid.uuid4()).upper()[3:],
            "serie": serie_final,
            "folio": str(folio_final),
            "folio_interno": folio_interno,
            "fecha": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            # Finanzas
            "subtotal": f"{subtotal:.2f}",
            "iva": f"{iva:.2f}",
            "retenciones": f"{retenciones:.2f}",
            "total": f"{total:.2f}",
            "forma_pago": getattr(cliente, "forma_pago", "99") or "99",
            "metodo_pago": getattr(cliente, "metodo_pago", "PPD") or "PPD",
            "moneda": getattr(cliente, "moneda", "MXN") or "MXN",
            "tc": "1",
            "tipo_comprobante": "I",
            "condiciones_pago": (
                f"EN {getattr(cliente, 'dias_credito', 0)} DIAS"
                if getattr(cliente, "dias_credito", 0) > 0
                else "CONTADO"
            ),
            # Descripciones
            "descripcion_concepto": desc_concepto_factura,
            "descripcion_concepto_pdf": desc_concepto_pdf,
            "clave_prod_serv": clave_servicio_final,
            # Cliente y Destino
            "rfc_cliente": rfc_cli_final,
            "nombre_cliente": getattr(cliente, "razon_social", "PUBLICO EN GENERAL"),
            "cp_cliente": cp_cli_final,
            "direccion_cliente": direccion_cliente_real,
            "cp_destino": cp_destino_fisico,
            "regimen_cliente": regimen_cli_final,
            "uso_cfdi": uso_cfdi_final,
            # Operación Carta Porte
            "distancia_total": distancia_real,
            "peso_bruto": getattr(viaje, "peso_toneladas", 0) * 1000,
            # Materiales Peligrosos y Mercancía Física
            "sat_clave_producto": clave_mercancia_final,
            "es_material_peligroso": es_peligroso_final,
            "flag_peligroso_catalogo": catalogo_peligroso,
            "cve_material_peligroso": cve_limpia,
            "embalaje": getattr(viaje, "embalaje", ""),
            "descripcion_mercancia": mercancia_real,
            # Unidad + Seguros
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
            # Remolques
            "subtipo_remolque": get_sat_trailer_code(getattr(r1, "tipo", "")),
            "placa_remolque_1": (
                getattr(r1, "placas", "1XXXX99").replace("-", "") if r1 else "1XXXX99"
            ),
            "subtipo_remolque_2": get_sat_trailer_code(getattr(r2, "tipo", "")),
            "placa_remolque_2": (
                getattr(r2, "placas", "1XXXX99").replace("-", "") if r2 else "1XXXX99"
            ),
            # Operador
            "rfc_operador": rfc_op_final,
            "nombre_operador": (
                getattr(operador, "name", "OPERADOR") if operador else "OPERADOR"
            ),
            "licencia": (
                getattr(operador, "license_number", "LIC123") if operador else "LIC123"
            ),
            # Direcciones y Domicilios
            "estado_destino": estado_dest,
            "municipio_destino": municipio_dest,
            "domicilio_origen": str(viaje.origin or "DOMICILIO CONOCIDO")
            .replace("|", "")
            .strip()[:100],
            "domicilio_destino": direccion_destino_real,
            "leyenda_legal": self.leyenda_legal_db,
            "ocultar_montos": ocultar_montos,
            # CAMPOS EXTRA PDF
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
            "info_material_peligroso": (
                f"Mat. Peligroso: SÍ (ONU: {getattr(viaje, 'cve_material_peligroso', '')} - Emb: {getattr(viaje, 'embalaje', '')})"
                if es_peligroso_final
                else "Mat. Peligroso: NO"
            ),
            # COMERCIO EXTERIOR
            "tipo_operacion": str(
                getattr(viaje, "tipo_operacion", "nacional") or "nacional"
            ).lower(),
            "booking_referencia": getattr(viaje, "booking_referencia", "") or "",
            "pedimento": getattr(viaje, "pedimento", "") or "",
        }

        import json

        print("\n" + "📦" * 30)
        print("🔍 [DEBUG CARTA PORTE] DATOS FINALES PROCESADOS PARA XML:")
        print(
            f"👉 RFC Cliente: '{data_final['rfc_cliente']}' | CP Destino: '{data_final['cp_destino']}'"
        )
        print(
            f"👉 Domicilio Receptor XML (CP): '{data_final['cp_cliente']}' | Régimen: '{data_final['regimen_cliente']}' | Uso: '{data_final['uso_cfdi']}'"
        )
        print(
            f"👉 Mat. Peligroso Flag Cat: '{data_final['flag_peligroso_catalogo']}' | Es Peligroso XML: {data_final['es_material_peligroso']} | ONU: '{data_final['cve_material_peligroso']}'"
        )
        print("📦" * 30 + "\n")

        return data_final

    # =========================================================================
    # LÓGICA CARTA PORTE (LOGÍSTICA)
    # =========================================================================

    def _armar_xml_sin_sello(self, d: dict, relacion_uuid: str = None) -> str:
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

        # ⚡ AQUÍ ESTÁ EL TRUCO: xml_clean EN TODOS LOS RFCs PARA ESCAPAR EL SÍMBOLO & EN XML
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
            f'\n    <cfdi:CfdiRelacionados TipoRelacion="04">\n        <cfdi:CfdiRelacionado UUID="{relacion_uuid}" />\n    </cfdi:CfdiRelacionados>'
            if relacion_uuid
            else ""
        )

        remolques_xml = f'<cartaporte31:Remolque SubTipoRem="{d.get("subtipo_remolque", "CTR004")}" Placa="{xml_clean(d.get("placa_remolque_1", "1XXXX99"))}" />'
        if d.get("placa_remolque_2") and d["placa_remolque_2"] != "1XXXX99":
            remolques_xml += f'\n                    <cartaporte31:Remolque SubTipoRem="{d.get("subtipo_remolque_2", "CTR004")}" Placa="{xml_clean(d["placa_remolque_2"])}" />'

        clave_prod_xml = html.escape(str(d.get("sat_clave_producto", "01010101")))
        flag_cat = str(d.get("flag_peligroso_catalogo", "0")).strip()
        mat_peligroso_attr = ""
        es_peligroso_final_xml = False

        if flag_cat == "0":
            mat_peligroso_attr = ""
            es_peligroso_final_xml = False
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
        <cartaporte31:CartaPorte Version="3.1" IdCCP="{d['id_ccp']}" TranspInternac="No" TotalDistRec="{d['distancia_total']}">
            {ubicaciones_xml}
            <cartaporte31:Mercancias PesoBrutoTotal="{d['peso_bruto']}" UnidadPeso="KGM" NumTotalMercancias="1">
                <cartaporte31:Mercancia BienesTransp="{clave_prod_xml}" Descripcion="{desc_mercancia_xml}" Cantidad="1" ClaveUnidad="H87" PesoEnKg="{d['peso_bruto']}" Unidad="pza"{mat_peligroso_attr} />
                <cartaporte31:Autotransporte PermSCT="{d['permiso_sct']}" NumPermisoSCT="{xml_clean(d['num_permiso'])}">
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

    def _guardar_xml_disco(self, cfdi_bytes: bytes, uuid_timbrado: str):
        """
        Guarda el archivo XML timbrado en el directorio de almacenamiento especificado.
        """
        try:
            # Creamos la ruta completa combinando el directorio y el UUID
            xml_path = self.storage_dir / f"{uuid_timbrado}.xml"

            # Escribimos los bytes del XML ('wb' es para escritura de bytes)
            with open(xml_path, "wb") as f:
                f.write(cfdi_bytes)

            logger.info(f"💾 XML guardado en disco correctamente: {xml_path}")
        except Exception as e:
            logger.error(f"❌ Error crítico al guardar el XML en disco: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Error interno del servidor al almacenar el archivo XML: {str(e)}",
            )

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

    def _importar_comprobante_ws(
        self,
        data,
        relacion_uuid=None,
        factura_db: Optional[ReceivableInvoice] = None,
    ):
        logger.info("Generando XML Carta Porte y enviando al PAC...")
        xml_base = self._armar_xml_sin_sello(data, relacion_uuid)

        with open(self.path_cer, "rb") as f:
            cer_data = f.read()
            cert = x509.load_der_x509_certificate(cer_data)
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
            result = client_zeep.service.timbrar(
                self.pac_user, self.pac_pass, xml_sellado.encode("utf-8"), False
            )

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
                fecha_timbrado_sat = tfd_node.get("FechaTimbrado", "")
                data["fecha_timbrado"] = fecha_timbrado_sat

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
                logger.info(
                    f"¡PDF GENERADO EXITOSAMENTE PARA LA CARTA PORTE: {uuid_timbrado}!"
                )
            except Exception as e:
                logger.error(f"Error generando PDF: {e}")

            class PACResult:
                pass

            ret = PACResult()
            ret.uuid = uuid_timbrado

            # --- NUEVO: Pasamos la serie y folio reales ---
            try:
                root_xml = etree.fromstring(cfdi_bytes)
                ret.serie = root_xml.get("Serie")
                ret.folio = root_xml.get("Folio")
            except Exception:
                ret.serie = None
                ret.folio = None
            # ----------------------------------------------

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
        cp_val = str(d.get("cp_cliente", "")).strip()

        if dir_cliente and cp_val:
            # Expresión regular (?i) insensible a mayúsculas/minúsculas. \b valida palabras completas.
            # Captura de manera segura: "CP", "C.P.", "c.p.", "c.p", "C. P."
            tiene_cp_texto = re.search(
                r"(?i)\b(c\.?\s*p\.?|código\s*postal|codigo\s*postal)\b",
                str(dir_cliente),
            )
            tiene_cp_numerico = cp_val in str(dir_cliente)

            # Si NO viene el texto 'CP' ni el número del código postal escrito dentro de la dirección...
            if not (tiene_cp_texto or tiene_cp_numerico):
                # Se lo añadimos limpiamente al final para asegurar cobertura
                d["direccion_cliente"] = (
                    f"{str(dir_cliente).rstrip(', ')}, C.P. {cp_val}"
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
        total_str = f"{_clean_float(d.get('total', 0)):,.2f}"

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

        conceptos_render = [
            {
                "clave": d.get("clave_prod_serv", "78101802"),
                "cantidad": "1.00",
                "unidad": (
                    "ACT"
                    if "Pago" in d.get("descripcion_concepto", "")
                    else "E48 - SRV"
                ),
                "descripcion": d.get(
                    "descripcion_concepto_pdf", d.get("descripcion_concepto", "PAGO")
                ),
                "detalles_extra": " | ".join(partes_extra),
                "precio": subtotal_str,
                "importe": subtotal_str,
            }
        ]

        es_pel_pdf = "Sí" if d.get("es_material_peligroso") else "No"
        info_material_peligroso = f"Material Peligroso: {es_pel_pdf}"

        if es_pel_pdf == "Sí":
            info_material_peligroso += f" | Clave ONU: {d.get('cve_material_peligroso', '')} | Embalaje: {d.get('embalaje', '')}"

        context = {
            **d,
            "subtotal": subtotal_str,
            "iva": iva_str,
            "retenciones": retenciones_str,
            "total": total_str,
            "peso_bruto": f"{_clean_float(d.get('peso_bruto', 0)):,.2f}",
            "distancia_total": f"{int(_clean_float(d.get('distancia_total', 0))):,}",
            "conceptos": conceptos_render,
            "rfc_emisor": self.emisor_rfc,
            "nombre_emisor": self.emisor_nombre,
            "cp_emisor": self.emisor_cp,
            "regimen_emisor": self.emisor_regimen,
            "uuid": uuid,
            "folio_interno": d.get(
                "folio_interno", f"{d.get('serie', 'F')}-{d.get('folio', '')}"
            ),
            "fecha_emision": d.get("fecha_timbrado", d.get("fecha", "")).replace(
                "T", " "
            ),
            "logo_src": logo_src,
            "qr_src": qr_src,
            "metodo_pago": d.get("metodo_pago", "PPD"),
            "tipo_comprobante": "I (Ingreso)",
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
            "domicilio_destino": f"{d.get('municipio_destino', '')}, {d.get('estado_destino', '')}, C.P. {d.get('cp_destino', '')}",
            "leyenda_legal": d.get("leyenda_legal", self.leyenda_legal_db),
            "info_material_peligroso": info_material_peligroso,
        }

        env = Environment(loader=FileSystemLoader(str(self.templates_dir)))
        html_out = env.get_template("carta_porte.html").render(context)
        pdf_path = self.storage_dir / f"{uuid}.pdf"
        HTML(string=html_out, base_url=self.templates_dir.as_uri()).write_pdf(
            str(pdf_path)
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
        if factura_pendiente:
            raise HTTPException(
                status_code=202,
                detail=(
                    f"La factura {factura_pendiente.folio_interno} sigue en PENDIENTE_TIMBRADO. "
                    "No se generará otro timbre hasta conciliar/reintentar ese registro."
                ),
            )

        logger.error(
            f"🚑 DEBUG DATOS SEGURO -> Aseguradora: '{raw_data.get('aseguradora_med_ambiente')}' | Póliza: '{raw_data.get('poliza_med_ambiente')}'"
        )

        try:
            validated_payload = SatCfdiPayload(**raw_data)
            data = {**raw_data, **validated_payload.model_dump()}

            # =====================================================================
            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            # Si el modelo Pydantic sobreescribió silenciosamente el RFC o Nombre
            # por culpa del símbolo '&', forzamos a que conserve los valores reales.
            # =====================================================================
            if raw_data.get("rfc_cliente"):
                data["rfc_cliente"] = raw_data["rfc_cliente"]
            if raw_data.get("nombre_cliente"):
                data["nombre_cliente"] = raw_data["nombre_cliente"]

        except ValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Faltan datos requeridos (Nominal): {e.errors()[0]['msg']}",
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
            moneda="MXN",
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
            resultado_pac = self._importar_comprobante_ws(data, relacion_uuid=None, factura_db=nueva_factura)
            uuid_generado = getattr(resultado_pac, "uuid", None)

            # --- NUEVO: El XML manda. Obligamos a la BD a adoptar el folio legal ---
            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                nueva_factura.folio_interno = f"{serie_real}-{folio_real}"
            # -----------------------------------------------------------------------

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
        # --- NUEVO: Extraemos el UUID de la pantalla (Refacturación) ---
        uuid_frontend = getattr(invoice_data, "uuid_relacionado", None)
        # ----------------------------------------------------------------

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
            validated_payload = SatCfdiPayload(**raw_data)
            data = {**raw_data, **validated_payload.model_dump()}

            # =====================================================================
            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            # Si el modelo Pydantic sobreescribió silenciosamente el RFC o Nombre
            # por culpa del símbolo '&', forzamos a que conserve los valores reales.
            # =====================================================================
            if raw_data.get("rfc_cliente"):
                data["rfc_cliente"] = raw_data["rfc_cliente"]
            if raw_data.get("nombre_cliente"):
                data["nombre_cliente"] = raw_data["nombre_cliente"]

        except ValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Error de validación CFDI: {e.errors()[0]['msg']}",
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
            if factura.status_sat == "PENDIENTE_TIMBRADO":
                raise HTTPException(
                    status_code=202,
                    detail=(
                        f"La factura {factura.folio_interno} sigue en PENDIENTE_TIMBRADO. "
                        "No se generará otro timbre hasta conciliar/reintentar ese registro."
                    ),
                )
            factura.status_sat = "PROCESANDO"
            factura.concepto = str(data["descripcion_concepto"])[:255]
            factura.monto_total = monto_total
            factura.subtotal = Decimal(str(_clean_float(data["subtotal"])))
            factura.iva = Decimal(str(_clean_float(data["iva"])))
            factura.retenciones = Decimal(str(_clean_float(data["retenciones"])))
            # --- NUEVO: Actualizamos el UUID relacionado en la BD ---
            factura.uuid_relacionado = uuid_frontend
        else:
            factura = ReceivableInvoice(
                client_id=viaje.client_id,
                sub_client_id=viaje.sub_client_id,
                folio_interno=data.get("folio_interno"),
                viaje_id=viaje.id,
                uuid=None,
                # --- NUEVO: Guardamos el UUID relacionado en la BD ---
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
                moneda="MXN",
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
            # --- NUEVO: Pasamos el UUID al motor XML para generar el nodo 04 ---
            resultado_pac = self._importar_comprobante_ws(
                data, relacion_uuid=uuid_frontend, factura_db=factura
            )
            # -------------------------------------------------------------------

            uuid_generado = getattr(resultado_pac, "uuid", None)

            # --- NUEVO: El XML manda. Obligamos a la BD a adoptar el folio legal ---
            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                factura.folio_interno = f"{serie_real}-{folio_real}"
            # -----------------------------------------------------------------------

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



    def generar_factura_final_relacionada(
        self, invoice_data: ReceivableInvoiceCreate
    ) -> ReceivableInvoice:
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

            # =====================================================================
            # 🛡️ FIX AMPERSAND (&): BYPASS PYDANTIC
            # Si el modelo Pydantic sobreescribió silenciosamente el RFC o Nombre
            # por culpa del símbolo '&', forzamos a que conserve los valores reales.
            # =====================================================================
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
                moneda="MXN",
                fecha_emision=date.today(),
                fecha_vencimiento=date.today() + timedelta(days=dias_credito),
                metodo_pago=data.get("metodo_pago", "PPD"),
                forma_pago=data.get("forma_pago", "99"),
                tipo_comprobante="I",
            )
            self.db.add(factura)

        # 1. Hacemos flush para que Postgres le asigne el 'id' a la nueva 'factura' (Aún no es definitivo)
        self.db.flush()

        # 2. Le inyectamos el ID de la factura recién creada a la Carta Porte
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

            # --- NUEVO: El XML manda. Obligamos a la BD a adoptar el folio legal ---
            serie_real = getattr(resultado_pac, "serie", None)
            folio_real = getattr(resultado_pac, "folio", None)
            if serie_real and folio_real:
                factura.folio_interno = f"{serie_real}-{folio_real}"
            # -----------------------------------------------------------------------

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

    def cancelar_factura_nominal(
        self, invoice_id: int, motivo: str = "01", uuid_sustituto: str = None
    ):
        from app.models.models import ReceivableInvoice
        from datetime import datetime

        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not factura or not factura.uuid:
            raise ValueError("Factura no encontrada o sin UUID.")

        logger.info(f"Cancelando en SAT UUID: {factura.uuid} Motivo: {motivo}")

        try:
            with open(self.path_cer, "rb") as f_cer:
                cer_bytes = f_cer.read()
            with open(self.path_key, "rb") as f_key:
                key_bytes = f_key.read()

            sustituto_str = uuid_sustituto if uuid_sustituto else ""
            uuid_formateado_sat = f"{factura.uuid.strip()}|{motivo}|{sustituto_str}"

            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)

            resultado = client_zeep.service.cancelar(
                usuario=self.pac_user,
                password=self.pac_pass,
                uuids=[uuid_formateado_sat],
                derCertCSD=cer_bytes,
                derKeyCSD=key_bytes,
                contrasenaCSD=self.key_password,
            )

            if int(getattr(resultado, "status", 0)) not in [200, 201, 202]:
                raise Exception(f"Rechazo del PAC: {resultado.mensaje}")

            res_sat = resultado.resultados[0]
            codigo_sat = int(getattr(res_sat, "status", 0))
            mensaje_sat = str(getattr(res_sat, "mensaje", "")).lower()

            # Lógica Asíncrona (201 es En Proceso, 202/200 es Cancelado)
            if codigo_sat == 201 or "proceso" in mensaje_sat:
                factura.status_sat = "PROCESO_CANCELACION"
            else:
                factura.status_sat = "CANCELADO"

            factura.motivo_cancelacion = motivo
            factura.fecha_cancelacion = datetime.utcnow()
            self.db.commit()
            return {"status": "success", "estado": factura.status_sat}

        except Exception as e:
            logger.error(f"Error al cancelar UUID {factura.uuid}: {e}")
            if is_pac_timeout_error(e):
                factura.status_sat = "PENDIENTE_CANCELAR_SAT"
                factura.detalle_sat = "Timeout esperando respuesta del PAC. La cancelación quedó pendiente de reintento/verificación."
                register_sat_retry(
                    self.db,
                    invoice=factura,
                    operation_type="cancelacion",
                    source_service=self.__class__.__name__,
                    error=e,
                    payload={
                        "invoice_id": factura.id,
                        "uuid": factura.uuid,
                        "motivo": motivo,
                        "uuid_sustituto": uuid_sustituto,
                    },
                    http_status=202,
                )
                self.db.commit()
                raise HTTPException(
                    status_code=202,
                    detail="El PAC tardó en responder. La cancelación quedó pendiente y será reintentada.",
                )
            factura.status_sat = "ERROR_SAT"
            factura.motivo_cancelacion = str(e)[:5]
            self.db.commit()
            raise HTTPException(status_code=500, detail=f"Fallo comunicación PAC: {e}")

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
                self.cancelar_factura_nominal(
                    factura.id,
                    factura.motivo_cancelacion or "01",
                    factura.uuid_relacionado or "",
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
