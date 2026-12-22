import os
import base64
import html
import logging
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Optional

import qrcode
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_der_private_key
from fastapi import HTTPException
from jinja2 import Environment, FileSystemLoader
from lxml import etree
from sqlalchemy.orm import Session, noload
from weasyprint import HTML
from zeep.plugins import HistoryPlugin

from app.integrations.sat.billing_service import formatear_importe_letra, xml_clean
from app.integrations.sat.soap_client import create_pac_client, is_pac_timeout_error
from app.models.models import (
    AuditLog,
    Client as ClientModel,
    InvoiceStatus,
    ReceivableCreditNote,
    ReceivableInvoice,
    RecordStatus,
    SystemConfig,
)

logger = logging.getLogger("billing.audit")


class CreditNoteService:
    """
    MOTOR AISLADO DE NOTAS DE CRÉDITO (CFDI 4.0 TIPO 'E'):
    Separado de Carta Porte, Factura Libre y REP 2.0 para evitar regresiones.
    """

    def __init__(self, db: Session):
        self.db = db
        self.env = os.getenv("ENVIRONMENT", "PROD").upper()
        self.suffix = "_qa" if self.env == "QA" else ""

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
            .replace(", S.A. DE C.V.", "")
            .replace(" S.A. DE C.V.", "")
            .replace(", SA DE CV", "")
            .replace(" SA DE CV", "")
            .rstrip(",. ")
            .strip()
        )
        self.emisor_nombre = (
            "RAPIDOS 3T" if self.emisor_rfc == "EKU9003173C9" else raw_emisor
        )
        self.emisor_regimen = (
            regimen_conf.value if regimen_conf and regimen_conf.value else "624"
        )
        self.emisor_cp = (
            str(cp_conf.value).strip() if cp_conf and cp_conf.value else "91808"
        )

    def _get_y_avanzar_folio_nc(self) -> int:
        config_key = "folio_actual_NC"
        secuencia = (
            self.db.query(SystemConfig)
            .filter(SystemConfig.key == config_key)
            .options(noload("*"))
            .with_for_update()
            .first()
        )
        if not secuencia:
            ult_folio = 0
            registros = self.db.query(ReceivableCreditNote.folio_interno).all()
            for (f_int,) in registros:
                if f_int and "-" in f_int:
                    try:
                        ult_folio = max(ult_folio, int(f_int.split("-")[1]))
                    except ValueError:
                        pass
            nuevo_folio = ult_folio + 1
            secuencia = SystemConfig(
                key=config_key,
                value=str(nuevo_folio),
                grupo="folios",
                tipo="integer",
            )
            self.db.add(secuencia)
        else:
            nuevo_folio = int(secuencia.value) + 1
            secuencia.value = str(nuevo_folio)

        self.db.flush()
        return nuevo_folio

    def _generar_sello_xslt(self, xml_bytes: bytes) -> tuple[str, str]:
        xslt_path = (
            Path(__file__).parent
            / "cadenas_sat_originales_base"
            / "cadenaoriginal_4_0.xslt.xml"
        )
        if not xslt_path.exists():
            raise FileNotFoundError(f"XSLT 4.0 no encontrado en {xslt_path}")

        parser = etree.XMLParser(
            load_dtd=False, no_network=True, resolve_entities=False
        )
        xslt_doc = etree.parse(str(xslt_path), parser=parser)
        transform = etree.XSLT(xslt_doc)
        xml_doc = etree.fromstring(xml_bytes, parser=parser)
        cadena_original = (
            str(transform(xml_doc))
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
        return base64.b64encode(signature).decode("utf-8"), cadena_original

    def _armar_xml_egreso_sin_sello(self, d: dict) -> str:
        sub = round(float(d["subtotal"]), 2)
        iva = round(float(d["iva"]), 2)
        ret = round(float(d["retenciones"]), 2)
        tot = round(sub + iva - ret, 2)
        tasa_iva = d.get("tasa_iva", "0.160000")

        tras_concepto = (
            f'<cfdi:Traslados><cfdi:Traslado Base="{sub:.2f}" Impuesto="002" '
            f'TipoFactor="Tasa" TasaOCuota="{tasa_iva}" Importe="{iva:.2f}" /></cfdi:Traslados>'
            if iva > 0
            else ""
        )
        ret_concepto = (
            f'<cfdi:Retenciones><cfdi:Retencion Base="{sub:.2f}" Impuesto="002" '
            f'TipoFactor="Tasa" TasaOCuota="0.040000" Importe="{ret:.2f}" /></cfdi:Retenciones>'
            if ret > 0
            else ""
        )
        imp_concepto = (
            f"<cfdi:Impuestos>{tras_concepto}{ret_concepto}</cfdi:Impuestos>"
            if (tras_concepto or ret_concepto)
            else ""
        )
        obj_imp = "02" if imp_concepto else "01"

        global_ret = (
            f'<cfdi:Retenciones><cfdi:Retencion Impuesto="002" Importe="{ret:.2f}" /></cfdi:Retenciones>'
            if ret > 0
            else ""
        )
        global_tras = (
            f'<cfdi:Traslados><cfdi:Traslado Base="{sub:.2f}" Impuesto="002" '
            f'TipoFactor="Tasa" TasaOCuota="{tasa_iva}" Importe="{iva:.2f}" /></cfdi:Traslados>'
            if iva > 0
            else ""
        )
        global_imp = ""
        if global_ret or global_tras:
            attr_r = f' TotalImpuestosRetenidos="{ret:.2f}"' if ret > 0 else ""
            attr_t = f' TotalImpuestosTrasladados="{iva:.2f}"' if iva > 0 else ""
            global_imp = (
                f"<cfdi:Impuestos{attr_r}{attr_t}>{global_ret}{global_tras}</cfdi:Impuestos>"
            )

        desc_xml = html.escape(str(d["concepto"]).replace("|", "-").strip())

        return f"""<?xml version="1.0" encoding="UTF-8"?>
<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="http://www.sat.gob.mx/cfd/4 http://www.sat.gob.mx/sitio_internet/cfd/4/cfdv40.xsd" Version="4.0" Fecha="{d['fecha']}" Serie="{d['serie']}" Folio="{d['folio']}" FormaPago="{d['forma_pago']}" SubTotal="{sub:.2f}" Moneda="{d['moneda']}" TipoCambio="{d['tc']}" Total="{tot:.2f}" TipoDeComprobante="E" Exportacion="01" MetodoPago="{d['metodo_pago']}" LugarExpedicion="{self.emisor_cp}">
    <cfdi:CfdiRelacionados TipoRelacion="{d['tipo_relacion']}">
        <cfdi:CfdiRelacionado UUID="{str(d['uuid_relacionado']).strip()}" />
    </cfdi:CfdiRelacionados>
    <cfdi:Emisor Rfc="{xml_clean(self.emisor_rfc)}" Nombre="{xml_clean(self.emisor_nombre)}" RegimenFiscal="{self.emisor_regimen}" />
    <cfdi:Receptor Rfc="{xml_clean(d['rfc_cliente'])}" Nombre="{xml_clean(d['nombre_cliente'])}" DomicilioFiscalReceptor="{d['cp_cliente']}" RegimenFiscalReceptor="{d['regimen_cliente']}" UsoCFDI="{d['uso_cfdi']}" />
    <cfdi:Conceptos>
        <cfdi:Concepto ClaveProdServ="{d['clave_prod_serv']}" NoIdentificacion="001" Cantidad="1.00" ClaveUnidad="{d['clave_unidad']}" Unidad="Actividad" Descripcion="{desc_xml}" ValorUnitario="{sub:.2f}" Importe="{sub:.2f}" ObjetoImp="{obj_imp}">
            {imp_concepto}
        </cfdi:Concepto>
    </cfdi:Conceptos>
    {global_imp}
</cfdi:Comprobante>""".strip()

    def _generar_pdf_nc(self, d: dict, uuid_sat: str, cfdi_bytes: bytes):
        root = etree.fromstring(cfdi_bytes)
        ns = {
            "cfdi": "http://www.sat.gob.mx/cfd/4",
            "tfd": "http://www.sat.gob.mx/TimbreFiscalDigital",
        }
        tfd_node = root.xpath("//tfd:TimbreFiscalDigital", namespaces=ns)[0]
        s_sat = tfd_node.get("SelloSAT", "")
        c_sat = tfd_node.get("NoCertificadoSAT", "")
        s_emi = root.xpath("//cfdi:Comprobante/@Sello", namespaces=ns)[0]
        fecha_timbrado = tfd_node.get("FechaTimbrado", d["fecha"]).replace("T", " ")
        cadena_tfd = f"||{tfd_node.get('Version', '1.1')}|{uuid_sat}|{tfd_node.get('FechaTimbrado')}|{tfd_node.get('RfcProvCertif')}|{tfd_node.get('SelloCFD')}|{c_sat}||"

        total_f = float(d["total"])
        importe_letra = formatear_importe_letra(total_f, d["moneda"])

        qr_str = f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx?id={uuid_sat}&re={self.emisor_rfc}&rr={d['rfc_cliente']}&tt={total_f:.2f}&fe={s_emi[-8:]}"
        qr = qrcode.QRCode(version=1, box_size=10, border=2)
        qr.add_data(qr_str)
        qr.make(fit=True)
        buf = BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")

        logo_path = self.templates_dir / "assets" / "logo-black.png"
        logo_src = (
            f"data:image/png;base64,{base64.b64encode(logo_path.read_bytes()).decode('utf-8')}"
            if logo_path.exists()
            else ""
        )
        qr_src = f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode('utf-8')}"

        def chunk(txt: str, n: int = 105) -> str:
            t = str(txt or "").replace(" ", "").replace("\n", "")
            return " ".join([t[i : i + n] for i in range(0, len(t), n)])

        context = {
            **d,
            "uuid": uuid_sat,
            "fecha_emision": fecha_timbrado,
            "rfc_emisor": self.emisor_rfc,
            "nombre_emisor": self.emisor_nombre,
            "cp_emisor": self.emisor_cp,
            "regimen_emisor": self.emisor_regimen,
            "logo_src": logo_src,
            "qr_src": qr_src,
            "cert_sat": c_sat,
            "sello_sat": chunk(s_sat),
            "sello_emisor": chunk(s_emi),
            "cadena_original": chunk(cadena_tfd),
            "importe_letra": importe_letra,
            "subtotal": f"{float(d['subtotal']):,.2f}",
            "iva": f"{float(d['iva']):,.2f}",
            "retenciones": f"{float(d['retenciones']):,.2f}",
            "total": f"{total_f:,.2f}",
            "conceptos": [
                {
                    "clave": d["clave_prod_serv"],
                    "cantidad": "1.00",
                    "unidad": d["clave_unidad"],
                    "descripcion": d["concepto"],
                    "detalles_extra": f"Folio NC: {d['folio_interno']} | Aplica a: {d['folio_factura_origen']}",
                    "precio": f"{float(d['subtotal']):,.2f}",
                    "importe": f"{float(d['subtotal']):,.2f}",
                }
            ],
        }
        env = Environment(loader=FileSystemLoader(str(self.templates_dir)))
        html_out = env.get_template("nota_credito.html").render(context)
        HTML(string=html_out, base_url=self.templates_dir.as_uri()).write_pdf(
            str(self.storage_dir / f"{uuid_sat}.pdf")
        )

    def aplicar_descuento_saldo(
        self, nc: ReceivableCreditNote, user_id: Optional[int] = None
    ):
        if nc.saldo_aplicado:
            return
        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == nc.invoice_id)
            .options(noload("*"))
            .with_for_update()
            .first()
        )
        if not factura:
            return

        saldo_actual = round(float(factura.saldo_pendiente or 0), 2)
        # Si la factura ya estaba pagada ($0.00), la NC es solo fiscal y no altera el saldo CxC
        if saldo_actual <= 0.01:
            nc.saldo_aplicado = False
            self.db.add(nc)
            return

        nuevo_saldo = round(
            max(0.0, saldo_actual - float(nc.monto_total or 0)),
            2,
        )
        if nuevo_saldo <= 0.01:
            factura.saldo_pendiente = 0.0
            factura.estatus = InvoiceStatus.PAGADO
        else:
            factura.saldo_pendiente = nuevo_saldo
            factura.estatus = InvoiceStatus.PAGO_PARCIAL

        if user_id:
            factura.updated_by_id = user_id
            nc.updated_by_id = user_id

        nc.saldo_aplicado = True
        self.db.add(factura)
        self.db.add(nc)

    def revertir_descuento_saldo(
        self, nc: ReceivableCreditNote, user_id: Optional[int] = None
    ):
        if not nc.saldo_aplicado:
            return
        from app.models.models import ReceivableInvoicePayment

        factura = (
            self.db.query(ReceivableInvoice)
            .filter(ReceivableInvoice.id == nc.invoice_id)
            .options(noload("*"))
            .with_for_update()
            .first()
        )
        if factura:
            monto_origen = round(float(factura.monto_total or 0), 2)
            pagos_validos = (
                self.db.query(ReceivableInvoicePayment)
                .filter(
                    ReceivableInvoicePayment.invoice_id == factura.id,
                    ReceivableInvoicePayment.record_status != RecordStatus.ELIMINADO,
                    ReceivableInvoicePayment.estatus.notin_(
                        ["CANCELADO", "PROCESO_CANCELACION"]
                    ),
                )
                .all()
            )
            total_pagado = sum(float(p.monto or 0) for p in pagos_validos)
            tope_deuda = round(max(0.0, monto_origen - total_pagado), 2)

            restaurado = round(
                min(
                    tope_deuda,
                    float(factura.saldo_pendiente or 0) + float(nc.monto_total or 0),
                ),
                2,
            )
            factura.saldo_pendiente = restaurado
            if restaurado >= (monto_origen - 0.01):
                factura.estatus = InvoiceStatus.PENDIENTE
            elif restaurado <= 0.01:
                factura.saldo_pendiente = 0.0
                factura.estatus = InvoiceStatus.PAGADO
            else:
                factura.estatus = InvoiceStatus.PAGO_PARCIAL
            if user_id:
                factura.updated_by_id = user_id
            self.db.add(factura)

        nc.saldo_aplicado = False
        if user_id:
            nc.updated_by_id = user_id
        self.db.add(nc)



    def crear_y_timbrar_nota_credito(
        self, payload: dict, user_id: Optional[int] = None
    ) -> ReceivableCreditNote:
        invoice_id = int(payload.get("invoice_id") or 0)

        # Bloqueo transaccional corto sobre la factura origen para serializar peticiones concurrentes
        factura_origen = (
            self.db.query(ReceivableInvoice)
            .filter(
                ReceivableInvoice.id == invoice_id,
                ReceivableInvoice.record_status != RecordStatus.ELIMINADO,
            )
            .options(noload("*"))
            .with_for_update()
            .first()
        )
        if not factura_origen:
            raise HTTPException(status_code=404, detail="Factura origen no encontrada.")
        if factura_origen.is_nominal:
            raise HTTPException(
                status_code=400,
                detail="No aplica Nota de Crédito sobre Carta Porte Nominal.",
            )

        status_origen = str(factura_origen.status_sat or "").upper()
        estatus_fin_origen = (
            factura_origen.estatus.value
            if hasattr(factura_origen.estatus, "value")
            else str(factura_origen.estatus or "")
        ).lower()

        if not factura_origen.uuid or status_origen in [
            "PROVISIONAL",
            "ERROR_SAT",
            "PROCESANDO",
            "PENDIENTE_TIMBRADO",
        ]:
            raise HTTPException(
                status_code=400,
                detail="La factura origen debe estar timbrada con UUID oficial.",
            )
        if (
            status_origen in ["CANCELADO", "PROCESO_CANCELACION", "PENDIENTE_CANCELAR_SAT"]
            or estatus_fin_origen == InvoiceStatus.CANCELADO.value
        ):
            raise HTTPException(
                status_code=400,
                detail="No aplica Nota de Crédito sobre una factura cancelada o en cancelación.",
            )

        nc_en_curso = (
            self.db.query(ReceivableCreditNote)
            .filter(
                ReceivableCreditNote.invoice_id == factura_origen.id,
                ReceivableCreditNote.record_status != RecordStatus.ELIMINADO,
                ReceivableCreditNote.status_sat.in_(["PROCESANDO", "PENDIENTE_TIMBRADO"]),
            )
            .first()
        )
        if nc_en_curso:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Ya existe una Nota de Crédito ({nc_en_curso.folio_interno}) en proceso con el SAT "
                    "para esta factura. Verifica en el portal del PAC antes de emitir otra."
                ),
            )

        ncs_previas = (
            self.db.query(ReceivableCreditNote)
            .filter(
                ReceivableCreditNote.invoice_id == factura_origen.id,
                ReceivableCreditNote.record_status != RecordStatus.ELIMINADO,
                ReceivableCreditNote.uuid.isnot(None),
                ReceivableCreditNote.status_sat.notin_(["CANCELADO", "ERROR_SAT"]),
            )
            .all()
        )
        suma_ncs = sum(float(n.monto_total or 0) for n in ncs_previas)
        saldo_disp = round(float(factura_origen.monto_total or 0) - suma_ncs, 2)
        if saldo_disp <= 0.01:
            raise HTTPException(
                status_code=400,
                detail="Esta factura ya cuenta con Notas de Crédito por el 100% de su monto total.",
            )

        cliente = (
            self.db.query(ClientModel)
            .filter(ClientModel.id == factura_origen.client_id)
            .first()
        )
        if not cliente:
            raise HTTPException(
                status_code=400,
                detail="Cliente no encontrado en la factura origen.",
            )

        if not self.path_cer.exists() or not self.path_key.exists():
            raise HTTPException(
                status_code=500,
                detail="Los certificados CSD (.cer / .key) no se encontraron físicamente en el servidor.",
            )

        orig_sub = float(factura_origen.subtotal or 0)
        orig_iva = float(factura_origen.iva or 0)
        tasa_num = (
            0.08
            if (orig_sub > 0 and 0.075 <= (orig_iva / orig_sub) <= 0.085)
            else 0.16
        )
        tasa_str = "0.080000" if tasa_num == 0.08 else "0.160000"

        subtotal = round(float(payload.get("subtotal") or 0), 2)
        if subtotal <= 0:
            raise HTTPException(
                status_code=400, detail="El subtotal debe ser mayor a $0.00."
            )

        iva = (
            round(subtotal * tasa_num, 2)
            if payload.get("aplicar_iva", True)
            else 0.0
        )
        ret = (
            round(subtotal * 0.04, 2)
            if payload.get("aplicar_retencion", False)
            else 0.0
        )
        total = round(subtotal + iva - ret, 2)

        if total <= 0 or total > (saldo_disp + 0.01):
            raise HTTPException(
                status_code=400,
                detail=f"El total (${total:,.2f}) es inválido o supera el saldo disponible (${saldo_disp:,.2f}).",
            )

        metodo_pago = str(payload.get("metodo_pago") or "PUE").strip().upper()
        if metodo_pago not in ["PUE", "PPD"]:
            metodo_pago = "PUE"

        forma_pago = str(payload.get("forma_pago") or "15").strip().zfill(2)
        if metodo_pago == "PUE" and forma_pago == "99":
            raise HTTPException(
                status_code=400,
                detail="Con Método PUE la Forma de Pago no puede ser '99'.",
            )

        rfc_cli = (cliente.rfc or "XAXX010101000").strip().upper()
        if rfc_cli in ["XAXX010101000", "XEXX010101000"]:
            cp_cli, reg_cli, uso_cfdi = self.emisor_cp, "616", "S01"
        else:
            cp_cli = str(cliente.codigo_postal_fiscal or "").strip()
            reg_cli = str(cliente.regimen_fiscal or "601").strip()
            uso_cfdi = "S01" if reg_cli in ["616", "610"] else "G02"

        if len(cp_cli) != 5:
            raise HTTPException(
                status_code=400,
                detail="El cliente no cuenta con un C.P. fiscal válido de 5 dígitos.",
            )

        moneda = (
            (
                factura_origen.moneda.value
                if hasattr(factura_origen.moneda, "value")
                else str(factura_origen.moneda or "MXN").split(".")[-1]
            )
            .strip()
            .upper()
        )

        tc_num = 1.0 if moneda == "MXN" else float(payload.get("tipo_cambio") or 0)
        if moneda != "MXN" and tc_num <= 1.0:
            raise HTTPException(
                status_code=400, detail=f"Tipo de cambio inválido para {moneda}."
            )
        tc_str = (
            "1" if moneda == "MXN" else f"{tc_num:.4f}".rstrip("0").rstrip(".")
        )

        folio_num = self._get_y_avanzar_folio_nc()
        folio_interno = f"NC-{folio_num}"
        concepto = str(
            payload.get("concepto")
            or f"BONIFICACIÓN APLICADA A FACTURA {factura_origen.folio_interno}"
        ).strip()[:250]
        tipo_rel = str(payload.get("tipo_relacion") or "01").strip()
        if tipo_rel not in ["01", "03", "07"]:
            tipo_rel = "01"

        nombre_cli = (
            (cliente.razon_social or "PUBLICO EN GENERAL")
            .upper()
            .replace(", S.A. DE C.V.", "")
            .replace(" S.A. DE C.V.", "")
            .replace(", SA DE CV", "")
            .replace(" SA DE CV", "")
            .rstrip(",. ")
            .strip()
        )

        d = {
            "serie": "NC",
            "folio": str(folio_num),
            "folio_interno": folio_interno,
            "fecha": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "subtotal": f"{subtotal:.2f}",
            "iva": f"{iva:.2f}",
            "retenciones": f"{ret:.2f}",
            "total": f"{total:.2f}",
            "tasa_iva": tasa_str,
            "forma_pago": forma_pago,
            "metodo_pago": metodo_pago,
            "moneda": moneda,
            "tc": tc_str,
            "tipo_relacion": tipo_rel,
            "uuid_relacionado": factura_origen.uuid,
            "folio_factura_origen": factura_origen.folio_interno,
            "concepto": concepto,
            "clave_prod_serv": str(payload.get("clave_prod_serv") or "84111506"),
            "clave_unidad": str(payload.get("clave_unidad") or "ACT"),
            "rfc_cliente": rfc_cli,
            "nombre_cliente": nombre_cli,
            "cp_cliente": cp_cli,
            "direccion_cliente": getattr(cliente, "direccion_fiscal", "") or "",
            "regimen_cliente": reg_cli,
            "uso_cfdi": uso_cfdi,
        }

        nc = ReceivableCreditNote(
            invoice_id=factura_origen.id,
            client_id=cliente.id,
            folio_interno=folio_interno,
            uuid=None,
            uuid_relacionado=factura_origen.uuid,
            tipo_relacion=tipo_rel,
            uso_cfdi=uso_cfdi,
            metodo_pago=metodo_pago,
            forma_pago=forma_pago,
            moneda=moneda,
            tipo_cambio=tc_num,
            subtotal=subtotal,
            iva=iva,
            retenciones=ret,
            monto_total=total,
            concepto=concepto,
            fecha_emision=date.today(),
            status_sat="PROCESANDO",
            saldo_aplicado=False,
            created_by_id=user_id,
        )
        self.db.add(nc)
        self.db.commit()
        self.db.refresh(nc)

        try:
            xml_base = self._armar_xml_egreso_sin_sello(d)
            cer_data = self.path_cer.read_bytes()
            cert = x509.load_der_x509_certificate(cer_data, default_backend())
            cert_b64 = base64.b64encode(cer_data).decode("utf-8").replace("\n", "")
            sn_hex = format(cert.serial_number, "x")
            no_cert = "".join([sn_hex[i] for i in range(1, len(sn_hex), 2)])

            xml_con_cert = xml_base.replace(
                "<cfdi:Comprobante",
                f'<cfdi:Comprobante NoCertificado="{no_cert}" Certificado="{cert_b64}"',
            )
            sello_b64, _ = self._generar_sello_xslt(xml_con_cert.encode("utf-8"))
            xml_sellado = xml_con_cert.replace(
                "<cfdi:Comprobante", f'<cfdi:Comprobante Sello="{sello_b64}"'
            )

            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)
            result = client_zeep.service.timbrar(
                self.pac_user, self.pac_pass, xml_sellado.encode("utf-8"), False
            )
            if int(getattr(result, "status", 0)) != 200:
                raise ValueError(f"Error PAC: {result.mensaje}")
            res_sat = result.resultados[0]
            if int(getattr(res_sat, "status", 0)) != 200:
                raise ValueError(f"Error SAT: {res_sat.mensaje}")

            uuid_timbrado = str(res_sat.uuid).strip().upper()
            raw_cfdi = res_sat.cfdiTimbrado
            cfdi_bytes = (
                (
                    raw_cfdi.encode("utf-8")
                    if "<cfdi:Comprobante" in raw_cfdi
                    else base64.b64decode(raw_cfdi)
                )
                if isinstance(raw_cfdi, str)
                else raw_cfdi
            )

            (self.storage_dir / f"{uuid_timbrado}.xml").write_bytes(cfdi_bytes)

            nc.uuid = uuid_timbrado
            nc.status_sat = "TIMBRADA"
            nc.detalle_sat = "Timbrado exitosamente ante el SAT."
            nc.pdf_url = f"/api/sat/invoice/{uuid_timbrado}/pdf"
            nc.xml_url = f"/api/sat/invoice/{uuid_timbrado}/xml"

            self.aplicar_descuento_saldo(nc, user_id=user_id)
            self.db.commit()

            try:
                self._generar_pdf_nc(d, uuid_timbrado, cfdi_bytes)
            except Exception as pdf_err:
                logger.error(
                    f"Error generando PDF de Nota de Crédito {nc.folio_interno}: {pdf_err}"
                )

            self.db.refresh(nc)
            return nc

        except HTTPException:
            raise
        except Exception as e:
            if is_pac_timeout_error(e):
                nc.status_sat = "PENDIENTE_TIMBRADO"
                nc.detalle_sat = (
                    "Timeout del PAC; verifica en Solución Factible antes de reintentar."
                )
                self.db.commit()
                raise HTTPException(
                    status_code=202,
                    detail="El PAC tardó en responder. La Nota de Crédito quedó en PENDIENTE_TIMBRADO.",
                )
            nc.status_sat = "ERROR_SAT"
            nc.detalle_sat = str(e)[:1000]
            self.db.commit()
            raise HTTPException(
                status_code=400,
                detail=f"Fallo al timbrar Nota de Crédito: {str(e)}",
            )

    def cancelar_nota_credito_sat(
        self,
        credit_note_id: int,
        motivo: str = "02",
        user_id: Optional[int] = None,
    ) -> dict:
        nc = (
            self.db.query(ReceivableCreditNote)
            .filter_by(id=credit_note_id)
            .first()
        )
        if not nc or not nc.uuid:
            raise HTTPException(
                status_code=404,
                detail="Nota de Crédito no encontrada o sin UUID.",
            )

        try:
            client_zeep = create_pac_client(self.wsdl_timbrado, self.history)
            cer_bytes = self.path_cer.read_bytes()
            key_bytes = self.path_key.read_bytes()

            resultado = client_zeep.service.cancelar(
                usuario=self.pac_user,
                password=self.pac_pass,
                uuids=[f"{nc.uuid.strip()}|{motivo}|"],
                derCertCSD=cer_bytes,
                derKeyCSD=key_bytes,
                contrasenaCSD=self.key_password,
            )

            if int(getattr(resultado, "status", 0)) not in [200, 201, 202]:
                raise ValueError(f"Rechazo del PAC: {resultado.mensaje}")

            res_sat = resultado.resultados[0]
            codigo_sat = int(getattr(res_sat, "status", 0))
            mensaje_sat = str(getattr(res_sat, "mensaje", "")).lower()

            if codigo_sat not in [201, 202] and "proceso" not in mensaje_sat:
                raise ValueError(
                    f"Rechazo del SAT ({codigo_sat}): {res_sat.mensaje}"
                )

            if codigo_sat == 201 or "proceso" in mensaje_sat:
                nc.status_sat = "PROCESO_CANCELACION"
                nc.detalle_sat = (
                    "En espera de aceptación del receptor en Buzón Tributario."
                )
            else:
                nc.status_sat = "CANCELADO"
                nc.detalle_sat = "Cancelación aprobada por el SAT."
                self.revertir_descuento_saldo(nc, user_id=user_id)

            nc.motivo_cancelacion = motivo
            nc.fecha_cancelacion = datetime.utcnow()
            nc.intentos_cancelacion += 1

            self.db.add(
                AuditLog(
                    user_id=user_id,
                    accion=f"Nota de Crédito {nc.folio_interno} enviada a cancelar al SAT ({nc.status_sat})",
                    tipo_accion="CANCELACION_SAT",
                    modulo="CUENTAS_POR_COBRAR",
                    detalles=f'{{"uuid": "{nc.uuid}", "motivo": "{motivo}"}}',
                )
            )
            self.db.commit()
            return {
                "status": "success",
                "estado_sat": nc.status_sat,
                "message": f"Operación SAT: {res_sat.mensaje}",
                "uuid": nc.uuid,
            }
        except Exception as e:
            err_lower = str(e).lower()
            if (
                "previamente cancelado" in err_lower
                or "ya se encuentra cancelado" in err_lower
            ):
                nc.status_sat = "CANCELADO"
                nc.detalle_sat = "El SAT confirmó que ya se encontraba cancelada."
                self.revertir_descuento_saldo(nc, user_id=user_id)
                self.db.commit()
                return {
                    "status": "success",
                    "estado_sat": "CANCELADO",
                    "message": "Previamente cancelada en el SAT; saldo restaurado.",
                    "uuid": nc.uuid,
                }
            if is_pac_timeout_error(e):
                nc.intentos_cancelacion += 1
                nc.detalle_sat = "Timeout del PAC al solicitar cancelación; verifica estatus SAT."
                self.db.commit()
                raise HTTPException(
                    status_code=202,
                    detail="El PAC tardó en responder la cancelación. Consulta el estatus SAT en unos minutos.",
                )
            nc.intentos_cancelacion += 1
            nc.detalle_sat = f"Rechazo cancelación: {str(e)[:500]}"
            self.db.commit()
            raise HTTPException(
                status_code=400,
                detail=f"No se pudo cancelar la Nota de Crédito: {str(e)}",
            )