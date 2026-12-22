import logging
import os
import shutil
import json
import traceback
from datetime import datetime, timedelta, date
from typing import List, Dict, Any, Optional
from io import BytesIO

import pandas as pd
from pydantic import BaseModel
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File,
    Body,
    status,
    Form,
    Query,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from lxml import etree

from app.db.database import get_db
from app.models import models
from app.modules.auth.router import get_current_active_user
from app.modules.auth.router import RequirePermission

from openpyxl.drawing.image import Image as OpenpyxlImage

# IMPORTACIONES LOCALES (FSD)
from . import schemas, crud

logger = logging.getLogger(__name__)

# ÚNICA INSTANCIA DEL ROUTER
router = APIRouter(tags=["Finance"])


# Definimos un esquema rápido para recibir el array dinámico
class BulkUploadPayload(BaseModel):
    data: List[dict]


# =====================================================================
# CATEGORIES & COST CENTERS
# =====================================================================


@router.get("/cost-centers", response_model=List[schemas.CostCenterResponse])
def read_cost_centers(db: Session = Depends(get_db)):
    """Obtiene los Centros de Costos activos."""
    try:
        return (
            db.query(models.CostCenter).filter(models.CostCenter.activo == True).all()
        )
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN read_cost_centers  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# TREASURY & BANKS
# =====================================================================


@router.get("/bank-accounts", response_model=List[schemas.BankAccountResponse])
def read_bank_accounts(db: Session = Depends(get_db)):
    try:
        return crud.get_bank_accounts(db)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN read_bank_accounts  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/bank-accounts", response_model=schemas.BankAccountResponse)
def create_bank_account(
    account: schemas.BankAccountCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        return crud.create_bank_account(db, account, current_user.id)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN create_bank_account  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.patch("/bank-accounts/{account_id}", response_model=schemas.BankAccountResponse)
def update_bank_account(
    account_id: int,
    account_data: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        updated_account = crud.update_bank_account(
            db, account_id, account_data, current_user.id
        )
        if not updated_account:
            raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
        return updated_account
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN update_bank_account  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.delete("/bank-accounts/{account_id}")
def delete_bank_account(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        # <--- AUDITORÍA PARAM (Añadimos el user.id al CRUD)
        success = crud.delete_bank_account(db, account_id, user_id=current_user.id)
        if not success:
            raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
        return {"message": "Cuenta archivada exitosamente"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN delete_bank_account  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.get("/movements", response_model=List[schemas.BankMovementResponse])
def read_movements(db: Session = Depends(get_db)):
    try:
        return crud.get_bank_movements(db)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN read_movements  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.patch(
    "/movements/{movement_id}/conciliation", response_model=schemas.BankMovementResponse
)
def conciliate_movement(
    movement_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(
        get_current_active_user
    ),  # <--- AUDITORÍA PARAM
):
    try:
        # <--- AUDITORÍA PARAM (Pasamos el ID a la función conciliar)
        movement = crud.conciliate_bank_movement(
            db, movement_id, user_id=current_user.id
        )
        if not movement:
            raise HTTPException(status_code=404, detail="Movimiento no encontrado")
        return movement
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN conciliate_movement  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.delete("/movements/{movement_id}")
def delete_bank_movement(
    movement_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(RequirePermission("finance:delete_movement")),
):
    try:
        # <--- AUDITORÍA PARAM (Pasamos el ID de quién elimina el movimiento al CRUD)
        success = crud.delete_bank_movement(db, movement_id, user_id=current_user.id)
        if not success:
            raise HTTPException(status_code=404, detail="Movimiento no encontrado")
        return {"message": "Movimiento eliminado y saldo restaurado correctamente"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN delete_bank_movement  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/movements", response_model=schemas.BankMovementResponse)
def create_manual_movement(
    movement: schemas.BankMovementCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        return crud.create_bank_movement(db, movement, current_user.id)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN create_manual_movement  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# INVOICES (Carga Masiva CxP y Conciliación SAT)
# =====================================================================


@router.post("/invoices/bulk-upload")
async def bulk_upload_invoices(
    file: UploadFile = File(...),
    json_data: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        upload_dir = "app/storage/bulk_uploads"
        os.makedirs(upload_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        file_path = os.path.join(upload_dir, f"{timestamp}_{file.filename}")

        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        data = json.loads(json_data)
        # <--- AUDITORÍA PARAM (Pasamos current_user.id para la masiva de facturas)
        resultado = crud.process_sat_master_report(
            db=db,
            payload_data=data,
            original_file_name=file.filename,
            user_id=current_user.id,
        )
        return {**resultado, "file_stored": file_path}
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN bulk_upload_invoices  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# RECEIVABLES (Cuentas por Cobrar & Puente a Tesorería)
# =====================================================================


@router.get("/receivables")
def get_receivable_invoices(
    skip: int = 0, limit: int = 5000, db: Session = Depends(get_db)
):
    try:
        from sqlalchemy.orm import selectinload

        invoices = (
            db.query(models.ReceivableInvoice)
            .options(
                joinedload(models.ReceivableInvoice.client),
                joinedload(models.ReceivableInvoice.payments),
                joinedload(models.ReceivableInvoice.trip),
                selectinload(models.ReceivableInvoice.credit_notes),
            )
            .filter(
                models.ReceivableInvoice.record_status != models.RecordStatus.ELIMINADO,
                models.ReceivableInvoice.is_nominal == False,
            )
            .order_by(models.ReceivableInvoice.id.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )

        response = []
        for inv in invoices:
            if getattr(inv, "is_nominal", False) == True:
                continue

            pagos_list = [
                {
                    "id": p.id,
                    "fecha_pago": p.fecha_pago.isoformat() if p.fecha_pago else None,
                    "monto": p.monto,
                    "metodo_pago": p.metodo_pago,
                    "referencia": p.referencia or "S/R",
                    "cuenta_deposito": p.cuenta_deposito,
                    "complemento_uuid": p.complemento_uuid,
                    "estatus": getattr(p, "estatus", "ACTIVO"),
                }
                for p in inv.payments
            ]

            credit_notes_list = [
                {
                    "id": nc.id,
                    "folio_interno": nc.folio_interno,
                    "uuid": nc.uuid,
                    "uuid_relacionado": nc.uuid_relacionado,
                    "tipo_relacion": nc.tipo_relacion,
                    "uso_cfdi": nc.uso_cfdi,
                    "metodo_pago": nc.metodo_pago,
                    "forma_pago": nc.forma_pago,
                    "status_sat": nc.status_sat,
                    "saldo_aplicado": nc.saldo_aplicado,
                    "subtotal": nc.subtotal,
                    "iva": nc.iva,
                    "retenciones": nc.retenciones,
                    "monto_total": nc.monto_total,
                    "moneda": nc.moneda,
                    "concepto": nc.concepto,
                    "fecha_emision": (
                        nc.fecha_emision.isoformat() if nc.fecha_emision else None
                    ),
                    "fecha_cancelacion": (
                        nc.fecha_cancelacion.isoformat()
                        if nc.fecha_cancelacion
                        else None
                    ),
                    "motivo_cancelacion": nc.motivo_cancelacion,
                    "detalle_sat": nc.detalle_sat,
                    "pdf_url": nc.pdf_url,
                    "xml_url": nc.xml_url,
                }
                for nc in getattr(inv, "credit_notes", [])
                if nc.record_status != models.RecordStatus.ELIMINADO
            ]

            folio_display = inv.folio_interno or (
                f"CXC-TRP-{inv.viaje_id}"
                if inv.viaje_id
                else (
                    f"SAT-{str(inv.uuid)[:8]}" if inv.uuid else f"PROVISIONAL-{inv.id}"
                )
            )

            trip_data = None
            if inv.trip:
                conts = []
                if inv.trip.contenedor_1 and inv.trip.contenedor_1 not in ["N/A", ""]:
                    conts.append(inv.trip.contenedor_1)
                if inv.trip.contenedor_2 and inv.trip.contenedor_2 not in ["N/A", ""]:
                    conts.append(inv.trip.contenedor_2)
                contenedores_str = " / ".join(conts) if conts else "Sin contenedor"

                trip_data = {
                    "origen": inv.trip.origin,
                    "destino": inv.trip.destination,
                    "peso_toneladas": inv.trip.peso_toneladas,
                    "contenedores": contenedores_str,
                    "producto_sat": f"[{inv.trip.sat_clave_producto or '01010101'}] {inv.trip.descripcion_mercancia or 'Carga General'}",
                }

            estatus_val = (
                inv.estatus.value if hasattr(inv.estatus, "value") else str(inv.estatus)
            )
            moneda_val = (
                inv.moneda.value
                if hasattr(inv.moneda, "value")
                else str(inv.moneda or "MXN")
            )

            response.append(
                {
                    "id": inv.id,
                    "viaje_id": inv.viaje_id,
                    "sub_client_id": inv.sub_client_id,
                    "metodo_pago": getattr(inv, "metodo_pago", None),
                    "forma_pago": getattr(inv, "forma_pago", None),
                    "status_sat": inv.status_sat,
                    "detalle_sat": inv.detalle_sat,
                    "uuid": inv.uuid,
                    "uuid_relacionado": inv.uuid_relacionado,
                    "folio_interno": folio_display,
                    "concepto": inv.concepto or "Servicio de Flete",
                    "subtotal": inv.subtotal,
                    "iva": inv.iva,
                    "retenciones": inv.retenciones,
                    "monto_total": inv.monto_total,
                    "saldo_pendiente": inv.saldo_pendiente,
                    "fecha_emision": (
                        inv.fecha_emision.isoformat() if inv.fecha_emision else None
                    ),
                    "fecha_vencimiento": (
                        inv.fecha_vencimiento.isoformat()
                        if inv.fecha_vencimiento
                        else None
                    ),
                    "estatus": estatus_val,
                    "moneda": moneda_val,
                    "referencia": (
                        getattr(inv.trip, "referencia", "") if inv.trip else ""
                    ),
                    "trip_info": trip_data,
                    "pdf_url": inv.pdf_url,
                    "xml_url": inv.xml_url,
                    "payments": pagos_list,
                    "credit_notes": credit_notes_list,
                    "client": (
                        {
                            "id": inv.client.id,
                            "razon_social": inv.client.razon_social,
                            "rfc": inv.client.rfc,
                        }
                        if inv.client
                        else None
                    ),
                }
            )

        return response
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN get_receivable_invoices  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )



@router.delete("/receivables/{invoice_id}")
def delete_receivable_invoice(
    invoice_id: int,
    cascade: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(RequirePermission("finance:cancel_invoice")),
):
    """FIX: ELIMINACIÓN TOTAL EN CASCADA (VIAJE, DIÉSEL, LIQUIDACIÓN, TRAZABILIDAD)"""
    try:
        invoice = (
            db.query(models.ReceivableInvoice)
            .filter(models.ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not invoice:
            raise HTTPException(status_code=404, detail="Factura no encontrada")

        # =========================================================================
        # 🛡️ CANDADO FISCAL: NO ELIMINAR FACTURAS VIVAS EN EL SAT
        # =========================================================================
        if invoice.uuid and str(invoice.status_sat).upper() in [
            "TIMBRADO",
            "TIMBRADA",
            "VIGENTE",
        ]:
            raise HTTPException(
                status_code=403,
                detail="Bloqueo Fiscal: La factura se encuentra ACTIVA (Timbrada) ante el SAT. Debes ejecutar su cancelación fiscal oficial antes de eliminar el registro local.",
            )
        # =========================================================================

        if invoice.saldo_pendiente < invoice.monto_total:
            raise HTTPException(
                status_code=400,
                detail="Bloqueo de Tesorería: No se puede eliminar ni cancelar una factura que ya tiene cobros registrados. Anula los cobros primero.",
            )

        # 1. ACCIÓN PRINCIPAL: Cancelar Factura
        invoice.estatus = models.InvoiceStatus.CANCELADO
        invoice.record_status = models.RecordStatus.ELIMINADO
        invoice.updated_by_id = (
            current_user.id
        )  # <--- AUDITORÍA: El usuario eliminó esto

        # RESPALDO DEL VIAJE Y LIBERACIÓN
        trip_id_respaldo = invoice.viaje_id
        invoice.viaje_id = None  # Liberamos el viaje para poder refacturarlo

        # Si NO es cascada, terminamos aquí.
        if not cascade:
            db.commit()
            return {
                "message": "Factura eliminada. El viaje ha sido liberado para volver a liquidarse."
            }

        # 2. 🔴 DESTRUCCIÓN EN CASCADA ABSOLUTA (Si cascade == True)
        if trip_id_respaldo:
            trip = (
                db.query(models.Trip).filter(models.Trip.id == trip_id_respaldo).first()
            )
            if trip:
                # A. Eliminar el Viaje principal
                trip.record_status = models.RecordStatus.ELIMINADO
                trip.status = models.TripStatus.CERRADO
                trip.updated_by_id = current_user.id  # <--- AUDITORÍA

                # B. Recorrer tramos (legs) del viaje
                legs = (
                    db.query(models.TripLeg)
                    .filter(models.TripLeg.trip_id == trip.id)
                    .all()
                )
                for leg in legs:
                    leg.record_status = models.RecordStatus.ELIMINADO
                    leg.updated_by_id = current_user.id  # <--- AUDITORÍA

                    # --- Liberar Unidad (Si estaba en ruta) ---
                    if leg.unit_id:
                        unit = (
                            db.query(models.Unit)
                            .filter(models.Unit.id == leg.unit_id)
                            .first()
                        )
                        if unit and unit.status == models.UnitStatus.EN_RUTA:
                            unit.status = models.UnitStatus.DISPONIBLE
                            unit.updated_by_id = current_user.id  # <--- AUDITORÍA

                    # --- Liberar Operador (Si estaba en ruta) ---
                    if leg.operator_id:
                        operator = (
                            db.query(models.Operator)
                            .filter(models.Operator.id == leg.operator_id)
                            .first()
                        )
                        if (
                            operator
                            and operator.status == models.OperatorStatus.EN_RUTA
                        ):
                            operator.status = models.OperatorStatus.ACTIVO
                            operator.updated_by_id = current_user.id  # <--- AUDITORÍA

                    # ---   TRAZABILIDAD (TIMELINE) ---
                    # Apagamos los eventos de rastreo para que no queden flotando
                    timeline_events = (
                        db.query(models.TripTimelineEvent)
                        .filter(models.TripTimelineEvent.trip_leg_id == leg.id)
                        .all()
                    )
                    for event in timeline_events:
                        event.record_status = models.RecordStatus.ELIMINADO
                        event.updated_by_id = current_user.id  # <--- AUDITORÍA

                    # ---   VALES DE DIÉSEL Y CONCILIACIÓN ---
                    fuel_logs = (
                        db.query(models.FuelLog)
                        .filter(models.FuelLog.trip_leg_id == leg.id)
                        .all()
                    )
                    for fuel in fuel_logs:
                        # Borrado lógico: desaparece del módulo
                        fuel.record_status = models.RecordStatus.ELIMINADO
                        fuel.trip_leg_id = None
                        # Limpiamos todo rastro de la conciliación
                        fuel.is_conciliated = False
                        fuel.km_sm = None
                        fuel.litros_sm = None
                        fuel.rendimiento_sm = None
                        fuel.diferencia_litros = None
                        fuel.rendimiento_real = None
                        fuel.updated_by_id = current_user.id  # <--- AUDITORÍA

                    # ---   LIQUIDACIÓN DEL OPERADOR Y SUS DESGLOSES ---
                    settlements = (
                        db.query(models.OperatorSettlement)
                        .filter(models.OperatorSettlement.trip_leg_id == leg.id)
                        .all()
                    )
                    for st in settlements:
                        st.record_status = models.RecordStatus.ELIMINADO
                        st.updated_by_id = current_user.id  # <--- AUDITORÍA

                        # También apagamos los conceptos internos (sueldo base, maniobras, etc)
                        concepts = (
                            db.query(models.OperatorSettlementConcept)
                            .filter(
                                models.OperatorSettlementConcept.operator_settlement_id
                                == st.id
                            )
                            .all()
                        )
                        for concept in concepts:
                            concept.record_status = models.RecordStatus.ELIMINADO
                            concept.updated_by_id = current_user.id  # <--- AUDITORÍA

        db.commit()
        return {
            "message": "Factura, viaje, diésel, liquidación y trazabilidad eliminados. Todo ha vuelto a su estado original."
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        import traceback

        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN delete_receivable_invoice  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/receivables/{invoice_id}/payments")
def register_receivable_payment(
    invoice_id: int,
    payment: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        from datetime import datetime

        # 1. Extraer la decisión del usuario (Por defecto True para apps viejas)
        generar_complemento_sat = payment.get("generar_complemento", True)

        # =========================================================
        # CAMINO 1: FLUJO COMPLETO CON SAT (Tu motor ya hace todo atómicamente)
        # =========================================================
        if generar_complemento_sat:
            from app.integrations.sat.payment_service import PaymentComplementService

            invoice = (
                db.query(models.ReceivableInvoice)
                .filter(models.ReceivableInvoice.id == invoice_id)
                .first()
            )
            if not invoice:
                raise HTTPException(status_code=404, detail="Factura no encontrada")

            # Formatear datos para tu PaymentComplementService
            monto_pago = float(payment.get("monto", 0))
            pagos_data = [{"invoice_id": invoice.id, "monto_pagado": monto_pago}]
            fecha_pago_str = payment.get("fecha_pago") or datetime.now().isoformat()
            cuenta_dep = payment.get("cuenta_deposito") or payment.get(
                "bank_account_id"
            )

            sat_service = PaymentComplementService(db)

            # Este método actualiza la BD, crea bancos y si el SAT falla, hace Rollback automático
            resultado = sat_service.registrar_pago_y_timbrar_complemento(
                client_id=invoice.client_id,
                pagos_data=pagos_data,
                forma_pago=payment.get("metodo_pago", "TRANSFERENCIA"),  # "03", etc.
                fecha_pago=fecha_pago_str,
                referencia=payment.get("referencia", ""),
                cuenta_deposito=cuenta_dep,
                banco_ordenante=payment.get("banco_ordenante", ""),
                cuenta_ordenante=payment.get("cuenta_ordenante", ""),
                user_id=current_user.id,
            )

            db.refresh(invoice)
            return {
                "message": "Pago y movimiento registrados, Complemento timbrado exitosamente en el SAT.",
                "nuevo_saldo_factura": invoice.saldo_pendiente,
                "estatus": (
                    invoice.estatus.value
                    if hasattr(invoice.estatus, "value")
                    else str(invoice.estatus)
                ),
                "complemento_uuid": resultado.get("data", {}).get("complemento_uuid"),
            }

        # =========================================================
        # CAMINO 2: FLUJO MANUAL DIFERIDO (Afecta banco y saldo localmente sin SAT)
        # =========================================================
        invoice = (
            db.query(models.ReceivableInvoice)
            .filter(models.ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not invoice:
            raise HTTPException(status_code=404, detail="Factura no encontrada")

        monto_pago = float(payment.get("monto", 0))
        if monto_pago <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")
        if monto_pago > invoice.saldo_pendiente:
            raise HTTPException(
                status_code=400, detail="El monto supera el saldo pendiente"
            )

        cuenta_id = payment.get("cuenta_deposito") or payment.get("bank_account_id")
        if not cuenta_id:
            raise HTTPException(
                status_code=400,
                detail="Debes especificar la cuenta bancaria de destino.",
            )

        # Calculamos parcialidad e importes financieros (vital para cuando se timbre en la Fase 2)
        pagos_previos = (
            db.query(models.ReceivableInvoicePayment)
            .filter(
                models.ReceivableInvoicePayment.invoice_id == invoice.id,
                models.ReceivableInvoicePayment.record_status == "A",
                models.ReceivableInvoicePayment.estatus != "CANCELADO",
            )
            .count()
        )
        parcialidad = pagos_previos + 1
        saldo_anterior = invoice.saldo_pendiente
        saldo_insoluto = max(0.0, saldo_anterior - monto_pago)

        nuevo_pago = models.ReceivableInvoicePayment(
            invoice_id=invoice.id,
            monto=monto_pago,
            metodo_pago=payment.get("metodo_pago", "TRANSFERENCIA"),
            referencia=payment.get("referencia", ""),
            cuenta_deposito=str(cuenta_id),
            parcialidad=parcialidad,
            saldo_anterior=saldo_anterior,
            saldo_insoluto=saldo_insoluto,
            created_by_id=current_user.id,
            # complemento_uuid queda nulo, indicando que es candidato para "Timbrar después"
        )
        db.add(nuevo_pago)

        invoice.saldo_pendiente -= monto_pago
        if invoice.saldo_pendiente <= 0:
            invoice.estatus = models.InvoiceStatus.PAGADO
        else:
            invoice.estatus = models.InvoiceStatus.PAGO_PARCIAL

        invoice.updated_by_id = current_user.id

        # Se registra en Tesorería
        movimiento_schema = schemas.BankMovementCreate(
            bank_account_id=int(cuenta_id),
            tipo="ingreso",
            monto=monto_pago,
            concepto=f"Cobro Fra. {invoice.folio_interno or invoice.uuid[:8]} (Por Timbrar)",
            referencia=payment.get("referencia", ""),
            origen_modulo="CxC",
        )
        crud.create_bank_movement(db, movimiento_schema, current_user.id)

        db.commit()
        db.refresh(invoice)

        return {
            "message": "Pago financiero registrado exitosamente. Complemento SAT pendiente de generar.",
            "nuevo_saldo_factura": invoice.saldo_pendiente,
            "estatus": (
                invoice.estatus.value
                if hasattr(invoice.estatus, "value")
                else str(invoice.estatus)
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN register_receivable_payment  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/receivables")
def create_manual_receivable(
    invoice_data: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        nueva_factura = crud.create_manual_receivable(db, invoice_data, current_user.id)
        return nueva_factura
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN create_manual_receivable  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/payments/upload-xml")
async def upload_payment_xml(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        content = await file.read()
        root = etree.fromstring(content)

        ns = {"pago20": "http://www.sat.gob.mx/Pagos20"}
        pagos = root.xpath("//pago20:Pago", namespaces=ns)
        if not pagos:
            raise HTTPException(
                status_code=400, detail="El XML no contiene complementos de pago."
            )

        pago = pagos[0]
        fecha_pago_str = pago.get("FechaPago")
        forma_pago = pago.get("FormaDePagoP", "03")

        doctos = root.xpath("//pago20:DoctoRelacionado", namespaces=ns)

        banco_xml = (
            db.query(models.BankAccount)
            .filter(models.BankAccount.alias == "Banco Automático XML")
            .first()
        )
        if not banco_xml:
            banco_xml = models.BankAccount(
                banco="Cobro Automático",
                numero_cuenta="00000000",
                alias="Banco Automático XML",
                tipo_cuenta="cobranza",
                saldo=0.0,
                created_by_id=current_user.id,
                estatus="activo",
            )
            db.add(banco_xml)
            db.flush()

        pagos_procesados = 0
        for doc in doctos:
            uuid_factura = doc.get("IdDocumento").upper()
            monto_pagado = float(doc.get("ImpPagado", "0.00"))

            factura = (
                db.query(models.ReceivableInvoice)
                .filter(models.ReceivableInvoice.uuid == uuid_factura)
                .first()
            )

            if factura and factura.saldo_pendiente > 0:
                nuevo_pago = models.ReceivableInvoicePayment(
                    invoice_id=factura.id,
                    fecha_pago=fecha_pago_str[:10],
                    monto=monto_pagado,
                    metodo_pago=forma_pago,
                    referencia="Carga XML REP",
                    cuenta_deposito=str(banco_xml.id),
                    created_by_id=current_user.id,
                )
                db.add(nuevo_pago)

                factura.saldo_pendiente -= monto_pagado
                if factura.saldo_pendiente <= 0:
                    factura.saldo_pendiente = 0
                    factura.estatus = models.InvoiceStatus.PAGADO
                else:
                    factura.estatus = models.InvoiceStatus.PAGO_PARCIAL

                factura.updated_by_id = current_user.id  # <--- AUDITORÍA

                mov_schema = schemas.BankMovementCreate(
                    bank_account_id=banco_xml.id,
                    tipo="ingreso",
                    monto=monto_pagado,
                    concepto=f"Cobro XML Fra. {factura.folio_interno}",
                    referencia="Carga XML REP",
                    origen_modulo="CxC",
                )
                crud.create_bank_movement(db, mov_schema, current_user.id)

                pagos_procesados += 1

        db.commit()
        return {
            "status": "success",
            "message": f"Se procesaron {pagos_procesados} pagos automáticamente y se enviaron a Tesorería.",
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN upload_payment_xml  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# SCRIPT SALVAVIDAS: ARREGLAR PAGOS HUÉRFANOS DE TESORERÍA
# =====================================================================


@router.post("/fix-orphan-payments")
def fix_orphan_payments(
    cuenta_destino_id: int = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        pagos_huerfanos = (
            db.query(models.ReceivableInvoicePayment)
            .filter(
                (models.ReceivableInvoicePayment.cuenta_deposito == "")
                | (models.ReceivableInvoicePayment.cuenta_deposito.is_(None))
            )
            .all()
        )

        if not pagos_huerfanos:
            return {
                "message": "Excelente, no tienes pagos huérfanos. Todo está cuadrado."
            }

        for pago in pagos_huerfanos:
            fecha_historica = pago.fecha_pago if pago.fecha_pago else datetime.now()

            mov_schema = schemas.BankMovementCreate(
                bank_account_id=cuenta_destino_id,
                tipo="ingreso",
                monto=pago.monto,
                fecha=fecha_historica,
                concepto=f"Sincronización Fra. ID {pago.invoice_id}",
                referencia=(
                    pago.referencia if pago.referencia else "Sincronización Histórica"
                ),
                origen_modulo="CxC",
            )

            crud.create_bank_movement(db, mov_schema, current_user.id)

            pago.cuenta_deposito = str(cuenta_destino_id)
            pago.updated_by_id = (
                current_user.id
            )  # <--- AUDITORÍA: El script fue activado por un humano

        db.commit()
        return {
            "message": f"¡Éxito! Se inyectaron {len(pagos_huerfanos)} cobros al banco. Tu Tesorería ahora refleja los ingresos reales."
        }

    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN fix_orphan_payments  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# PAGOS A PROVEEDORES Y CAJA CHICA
# =====================================================================


@router.post("/petty-cash")
def register_petty_cash(
    expense: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        movimiento = crud.register_petty_cash_expense(db, expense, current_user.id)
        return {
            "message": "Gasto de Caja Chica registrado exitosamente.",
            "movimiento_id": movimiento.id,
        }
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN register_petty_cash  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/receivables/{invoice_id}/reopen")
def reopen_receivable_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(RequirePermission("finance:reopen_invoice")),
):
    """FIX CRÍTICO TESORERÍA: Revertir cobros antes de reabrir factura respetando Notas de Crédito"""
    try:
        invoice = (
            db.query(models.ReceivableInvoice)
            .filter(models.ReceivableInvoice.id == invoice_id)
            .first()
        )
        if not invoice:
            raise HTTPException(status_code=404, detail="Factura no encontrada")

        if invoice.status_sat == "CANCELADO":
            raise HTTPException(
                status_code=400,
                detail="Operación denegada: Esta factura está oficialmente CANCELADA ante el SAT. No puedes reabrirla para cobro, debes emitir una nueva.",
            )

        # 1. Buscamos todos los pagos hechos a esta factura
        pagos = (
            db.query(models.ReceivableInvoicePayment)
            .filter(models.ReceivableInvoicePayment.invoice_id == invoice.id)
            .all()
        )

        for pago in pagos:
            # 2. Revertimos el dinero del banco
            if pago.cuenta_deposito:
                cuenta = (
                    db.query(models.BankAccount)
                    .filter(models.BankAccount.id == int(pago.cuenta_deposito))
                    .with_for_update(of=models.BankAccount)
                    .first()
                )
                if cuenta:
                    cuenta.saldo -= pago.monto
                    cuenta.updated_by_id = current_user.id

                    reverso = models.BankMovement(
                        bank_account_id=cuenta.id,
                        tipo="egreso",
                        monto=pago.monto,
                        concepto=f"Reverso de Cobro Anulado - Fra {invoice.folio_interno or invoice.id}",
                        referencia=f"CANC-COBRO-{pago.id}",
                        origen_modulo="CxC",
                        created_by_id=current_user.id,
                        fecha=datetime.now(),
                    )
                    db.add(reverso)

            # 3. Borramos el recibo de pago
            db.delete(pago)

        # 4. Restauramos el saldo de la factura descontando Notas de Crédito activas
        ncs_aplicadas = (
            db.query(models.ReceivableCreditNote)
            .filter(
                models.ReceivableCreditNote.invoice_id == invoice.id,
                models.ReceivableCreditNote.saldo_aplicado == True,
                models.ReceivableCreditNote.record_status != models.RecordStatus.ELIMINADO,
            )
            .all()
        )
        total_nc = sum(float(nc.monto_total or 0) for nc in ncs_aplicadas)
        monto_original = float(invoice.monto_total or 0)
        saldo_restaurado = round(max(0.0, monto_original - total_nc), 2)

        invoice.saldo_pendiente = saldo_restaurado
        if saldo_restaurado >= (monto_original - 0.01):
            invoice.estatus = models.InvoiceStatus.PENDIENTE
        elif saldo_restaurado <= 0.01:
            invoice.saldo_pendiente = 0.0
            invoice.estatus = models.InvoiceStatus.PAGADO
        else:
            invoice.estatus = models.InvoiceStatus.PAGO_PARCIAL

        invoice.updated_by_id = current_user.id

        if invoice.status_sat == "ERROR":
            invoice.status_sat = "PROVISIONAL"

        db.commit()
        db.refresh(invoice)

        return {
            "message": "Factura reabierta financieramente. El cobro fue anulado y el dinero se descontó del banco exitosamente."
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN reopen_receivable_invoice  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# OPERATOR SETTLEMENTS (Liquidaciones Operativas)
# =====================================================================


@router.post("/settlements/operator")
def process_settlement_for_operator(
    payload: schemas.OperatorSettlementPayload = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        resultado = crud.process_operator_settlement(db, payload, current_user.id)
        return resultado
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN process_settlement_for_operator  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =========================================================
# RUTAS DE CATEGORÍAS INDIRECTAS
# =========================================================


@router.get(
    "/indirect-categories", response_model=List[schemas.IndirectCategoryResponse]
)
def read_indirect_categories(db: Session = Depends(get_db)):
    try:
        return crud.get_indirect_categories(db)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN read_indirect_categories  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.post("/indirect-categories", response_model=schemas.IndirectCategoryResponse)
def create_indirect_category(
    payload: schemas.IndirectCategoryCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        return crud.create_indirect_category(db, payload, current_user.id)
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN create_indirect_category  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.put(
    "/indirect-categories/{cat_id}", response_model=schemas.IndirectCategoryResponse
)
def update_indirect_category(
    cat_id: int,
    payload: schemas.IndirectCategoryUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        cat = crud.update_indirect_category(db, cat_id, payload, current_user.id)
        if not cat:
            raise HTTPException(status_code=404, detail="Categoría no encontrada")
        return cat
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN update_indirect_category  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.delete("/indirect-categories/{cat_id}")
def delete_indirect_category(
    cat_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        success = crud.delete_indirect_category(db, cat_id, current_user.id)
        if not success:
            raise HTTPException(status_code=404, detail="Categoría no encontrada")
        return {"message": "Categoría eliminada exitosamente"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN delete_indirect_category  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# BÓVEDA DIGITAL (HISTORIAL CFDI)
# =====================================================================


@router.get("/cfdi-vault", response_model=schemas.CFDIHistoryResponse)
def get_cfdi_vault(
    tipo_documento: str,
    start_date: date = None,
    end_date: date = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    """
    Obtiene los registros de la bóveda (Facturas, Complementos, etc)
    tipo_documento: 'FACTURA_CLIENTE', 'FACTURA_PROVEEDOR', 'PAGO_CLIENTE'
    """
    try:
        records = crud.get_cfdi_vault_records(db, tipo_documento, start_date, end_date)
        return {"data": records, "total_records": len(records)}
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN get_cfdi_vault  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


@router.get(
    "/cfdi-vault/{tipo_documento}/{document_id}/timeline",
    response_model=List[schemas.CFDIActivityTimeline],
)
def get_cfdi_document_timeline(
    tipo_documento: str,
    document_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    """
    Obtiene la línea de tiempo de auditoría (quién canceló, quién emitió) de un CFDI específico.
    """
    try:
        timeline = crud.get_cfdi_timeline(db, tipo_documento, document_id)
        return timeline
    except Exception as e:
        db.rollback()
        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN get_cfdi_document_timeline  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# REPORTES Y ESTADOS DE CUENTA (ANTIGÜEDAD DE SALDOS)
# =====================================================================


@router.get("/export/aging")
def export_aging_report(
    module_type: str = Query(..., description="cxc o cxp"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    """
    Exporta un reporte de Antigüedad de Saldos en Excel con 2 pestañas:
    1. Consolidado por Cliente/Proveedor
    2. Detalle de Facturas
    """
    from sqlalchemy import and_, or_

    try:
        today = date.today()

        # 1. Armar la consulta base (Solo deuda real > 0)
        if module_type == "cxc":
            query = db.query(models.ReceivableInvoice).filter(
                models.ReceivableInvoice.saldo_pendiente > 0,
                models.ReceivableInvoice.record_status == "A",
                # En CXC, status_sat es un String, aquí sí podemos filtrar "ERROR"
                models.ReceivableInvoice.status_sat.notin_(["CANCELADO", "ERROR"]),
                models.ReceivableInvoice.is_nominal == False,
                or_(
                    models.ReceivableInvoice.folio_interno.ilike("F%"),
                    and_(
                        models.ReceivableInvoice.folio_interno.ilike("CP%"),
                        models.ReceivableInvoice.viaje_id.isnot(None),
                    ),
                    models.ReceivableInvoice.folio_interno.is_(None),
                    models.ReceivableInvoice.folio_interno == "",
                ),
            )
            if start_date:
                query = query.filter(
                    models.ReceivableInvoice.fecha_emision >= start_date
                )
            if end_date:
                query = query.filter(models.ReceivableInvoice.fecha_emision <= end_date)

        elif module_type == "cxp":
            query = db.query(models.PayableInvoice).filter(
                models.PayableInvoice.saldo_pendiente > 0,
                models.PayableInvoice.record_status == "A",
                # CORRECCIÓN AQUÍ: CXP usa un Enum estricto que no contiene "error"
                models.PayableInvoice.estatus != "cancelado",
            )
            if start_date:
                query = query.filter(models.PayableInvoice.fecha_emision >= start_date)
            if end_date:
                query = query.filter(models.PayableInvoice.fecha_emision <= end_date)
        else:
            raise HTTPException(
                status_code=400, detail="Tipo de módulo inválido. Usa 'cxc' o 'cxp'"
            )

        invoices = query.all()

        details_data = []
        summary_data = {}

        # 2. Procesar datos y calcular rangos de antigüedad
        for inv in invoices:
            if module_type == "cxc":
                entidad_nombre = (
                    inv.client.razon_social if inv.client else "Cliente Desconocido"
                )
                estatus_str = inv.status_sat
            else:
                entidad_nombre = (
                    inv.supplier.razon_social
                    if inv.supplier
                    else getattr(inv, "supplier_razon_social", "Proveedor Desconocido")
                )
                estatus_str = getattr(inv, "estatus", "pendiente")
                # Si estatus_str es un objeto de tipo Enum, sacamos su valor
                if hasattr(estatus_str, "value"):
                    estatus_str = estatus_str.value

            days_late = 0
            if inv.fecha_vencimiento:
                if isinstance(inv.fecha_vencimiento, str):
                    try:
                        v_date = datetime.strptime(
                            inv.fecha_vencimiento[:10], "%Y-%m-%d"
                        ).date()
                        days_late = (today - v_date).days
                    except:
                        days_late = 0
                else:
                    days_late = (today - inv.fecha_vencimiento).days

            monto_total = float(inv.monto_total or 0.0)
            saldo_pendiente = float(inv.saldo_pendiente or 0.0)

            fecha_emi_str = ""
            if inv.fecha_emision:
                fecha_emi_str = (
                    inv.fecha_emision
                    if isinstance(inv.fecha_emision, str)
                    else inv.fecha_emision.strftime("%Y-%m-%d")
                )

            fecha_ven_str = ""
            if inv.fecha_vencimiento:
                fecha_ven_str = (
                    inv.fecha_vencimiento
                    if isinstance(inv.fecha_vencimiento, str)
                    else inv.fecha_vencimiento.strftime("%Y-%m-%d")
                )

            # Guardar para la Pestaña 2 (Detalle Completo)
            details_data.append(
                {
                    "Folio": getattr(inv, "folio_interno", "")
                    or getattr(inv, "uuid", "")
                    or str(inv.id),
                    "Entidad": entidad_nombre,
                    "Concepto": inv.concepto or "S/D",
                    "Fecha Emisión": fecha_emi_str,
                    "Fecha Vencimiento": fecha_ven_str,
                    "Estatus": estatus_str,
                    "Monto Original (MXN)": monto_total,
                    "Saldo Pendiente (MXN)": saldo_pendiente,
                    "Días de Atraso": days_late if days_late > 0 else 0,
                }
            )

            # Acumular para la Pestaña 1 (Tabla Consolidada)
            if entidad_nombre not in summary_data:
                summary_data[entidad_nombre] = {
                    "Entidad": entidad_nombre,
                    "Deuda Total": 0.0,
                    "Al Corriente": 0.0,
                    "1 a 30 días": 0.0,
                    "31 a 60 días": 0.0,
                    "61 a 90 días": 0.0,
                    "Más de 90 días": 0.0,
                }

            summary_data[entidad_nombre]["Deuda Total"] += saldo_pendiente

            if days_late <= 0:
                summary_data[entidad_nombre]["Al Corriente"] += saldo_pendiente
            elif 1 <= days_late <= 30:
                summary_data[entidad_nombre]["1 a 30 días"] += saldo_pendiente
            elif 31 <= days_late <= 60:
                summary_data[entidad_nombre]["31 a 60 días"] += saldo_pendiente
            elif 61 <= days_late <= 90:
                summary_data[entidad_nombre]["61 a 90 días"] += saldo_pendiente
            else:
                summary_data[entidad_nombre]["Más de 90 días"] += saldo_pendiente

        # 3. Construir los DataFrames y formatear el Excel
        df_summary = pd.DataFrame(list(summary_data.values()))
        df_details = pd.DataFrame(details_data)

        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            if not df_summary.empty:
                df_summary.to_excel(
                    writer, sheet_name="Consolidado por Entidad", index=False
                )
            else:
                pd.DataFrame([{"Mensaje": "No hay deuda en este periodo"}]).to_excel(
                    writer, sheet_name="Consolidado por Entidad", index=False
                )

            if not df_details.empty:
                df_details.to_excel(
                    writer, sheet_name="Detalle de Facturas", index=False
                )
            else:
                pd.DataFrame([{"Mensaje": "No hay deuda en este periodo"}]).to_excel(
                    writer, sheet_name="Detalle de Facturas", index=False
                )

            # Ajuste automático del ancho de las columnas
            for sheet_name in writer.sheets:
                worksheet = writer.sheets[sheet_name]
                for column_cells in worksheet.columns:
                    max_length = 0
                    column = column_cells[0].column_letter
                    for cell in column_cells:
                        try:
                            if len(str(cell.value)) > max_length:
                                max_length = len(str(cell.value))
                        except:
                            pass
                    adjusted_width = max_length + 2
                    worksheet.column_dimensions[column].width = adjusted_width

        output.seek(0)

        # 4. Enviar el archivo
        filename = f"Antiguedad_Saldos_{module_type.upper()}_{today}.xlsx"
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        }

        return StreamingResponse(
            output,
            headers=headers,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    except Exception as e:
        db.rollback()
        import traceback

        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN export_aging_report  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# SCRIPT SALVAVIDAS: SINCRONIZAR FACTURAS CANCELADAS SAT VS LOCAL
# =====================================================================
@router.get(  # <-- 1. Cambiado a GET
    "/sync-cancelled-invoices", summary="Planchar Estatus de Facturas Canceladas"
)
def sync_cancelled_invoices(
    db: Session = Depends(get_db),
    # <-- 2. Se eliminó la validación del current_user para permitir el acceso directo del navegador
):
    """
    Sincroniza el estatus financiero de las facturas que ya fueron
    canceladas en el SAT (status_sat == 'CANCELADO' o 'ERROR_SAT')
    pero que localmente siguen como 'pendiente', 'pagado', etc.
    """
    try:
        # 1. Buscamos todas las facturas CxC que tengan discrepancias
        facturas_desincronizadas = (
            db.query(models.ReceivableInvoice)
            .filter(
                models.ReceivableInvoice.status_sat.in_(["CANCELADO", "ERROR_SAT"]),
                models.ReceivableInvoice.estatus != "cancelado",
            )
            .all()
        )

        if not facturas_desincronizadas:
            return {
                "status": "success",
                "message": "Todo está en orden. No hay facturas desincronizadas.",
            }

        count = 0
        for factura in facturas_desincronizadas:
            # 2. Planchamos el estatus financiero
            factura.estatus = models.InvoiceStatus.CANCELADO

            # 3. Opcional pero recomendado: Asegurarnos de que no deje deudas fantasma
            factura.saldo_pendiente = factura.monto_total

            count += 1

        # 4. Guardamos los cambios
        db.commit()

        return {
            "status": "success",
            "message": f"¡Éxito! Se corrigieron {count} facturas que estaban canceladas en el SAT pero pendientes en el sistema.",
        }

    except Exception as e:
        db.rollback()
        import traceback

        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\n  ERROR CRÍTICO EN sync_cancelled_invoices  \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        from fastapi import HTTPException

        raise HTTPException(
            status_code=500, detail=f"Cazador de bugs activado. Error real: {str(e)}"
        )


# =====================================================================
# SCRIPT SALVAVIDAS 2: MANDAR A CANCELAR REALMENTE AL SAT
# =====================================================================


@router.get("/force-cancel-sat-real", summary="Forzar cancelación en el SAT")
def force_cancel_sat_real(db: Session = Depends(get_db)):
    """
    Toma todas las facturas que localmente dicen 'CANCELADO' o 'PENDIENTE_CANCELAR_SAT'
    pero que el sistema jamás mandó a cancelar al SAT. Llama al PAC usando los sellos.
    """
    from app.integrations.sat.billing_service import BillingService

    service = BillingService(db)

    # 1. Buscar las facturas que dicen estar canceladas localmente O en sala de espera
    # y que sí tienen un UUID (es decir, que fueron timbradas)
    facturas_fantasmas = (
        db.query(models.ReceivableInvoice)
        .filter(
            models.ReceivableInvoice.status_sat.in_(
                ["CANCELADO", "PENDIENTE_CANCELAR_SAT"]
            ),  # <--- CORRECCIÓN AQUÍ
            models.ReceivableInvoice.uuid.isnot(None),
        )
        .all()
    )

    if not facturas_fantasmas:
        return {"message": "No se encontraron facturas para cancelar en el SAT."}

    resultados = []

    # 2. Recorremos una por una y las disparamos al PAC
    for fac in facturas_fantasmas:
        try:
            # Aquí usamos el método real (Motivo 02 = Emitido con errores sin relación)
            res = service.cancelar_factura_sat(invoice_id=fac.id, motivo="02")

            resultados.append(
                {
                    "folio": fac.folio_interno,
                    "uuid": fac.uuid,
                    "status": "¡ÉXITO EN EL SAT!",
                    "pac_mensaje": res.get("message", "Cancelada"),
                }
            )
        except Exception as e:
            resultados.append(
                {
                    "folio": fac.folio_interno,
                    "uuid": fac.uuid,
                    "status": "FALLO / RECHAZO",
                    "motivo_error": str(e),
                }
            )

    return {
        "mensaje": "Reporte de Sincronización Forzada con el SAT",
        "total_procesadas": len(facturas_fantasmas),
        "detalle": resultados,
    }


@router.post("/receivables/payments/{payment_id}/stamp")
def stamp_existing_payment(
    payment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    """
    Toma un pago que se registró financieramente sin generar complemento
    y ejecuta el timbrado en el SAT (Generación Diferida / Lote).
    """
    try:
        from app.integrations.sat.payment_service import PaymentComplementService

        # Aseguramos importar el modelo para poder buscar el folio
        from app.models.models import ReceivableInvoicePayment

        # 1. Buscamos el pago específico que el usuario clickeó en el Frontend
        pago = (
            db.query(ReceivableInvoicePayment)
            .filter(ReceivableInvoicePayment.id == payment_id)
            .first()
        )

        if not pago:
            raise HTTPException(status_code=404, detail="Pago no encontrado.")

        if not pago.folio_complemento:
            raise HTTPException(
                status_code=400,
                detail="El pago no tiene un folio de complemento (COM-XXXX) asignado.",
            )

        # 2. Instanciamos el servicio blindado
        sat_service = PaymentComplementService(db)

        # 3. TRUCO SENIOR: Traducimos el ID a Folio para procesar el lote completo
        resultado = sat_service.timbrar_pago_existente(
            folio_complemento=pago.folio_complemento, user_id=current_user.id
        )

        return resultado

    except ValueError as ve:
        # Errores de negocio (RFC inválido, montos no cuadran, etc.)
        raise HTTPException(status_code=400, detail=str(ve))
    except HTTPException:
        # Dejamos pasar los errores HTTP que ya vienen formateados (como el 202 de la cola de reintentos)
        raise
    except Exception as e:
        db.rollback()
        import traceback

        error_details = traceback.format_exc()
        print(
            "\n"
            + "=" * 50
            + "\nERROR CRÍTICO EN stamp_existing_payment \n"
            + error_details
            + "\n"
            + "=" * 50
            + "\n"
        )
        raise HTTPException(
            status_code=500, detail=f"Fallo al timbrar el pago. Error real: {str(e)}"
        )


# Asegúrate de tener BaseModel importado (ya lo tienes arriba en tu archivo)
class CancelPaymentsPayload(BaseModel):
    payment_ids: List[int]
    motivo: str = "02"  # 02 = Comprobante emitido con errores sin relación
    correo_notificacion: Optional[str] = None


@router.post("/receivables/payments/cancel")
def cancel_receivable_payments(
    payload: CancelPaymentsPayload,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    from app.integrations.sat.payment_service import PaymentComplementService
    from app.integrations.email.email_service import EmailService  # <--- NUEVO: Importamos el servicio de correos
    from datetime import datetime

    sat_service = PaymentComplementService(db)
    email_service = EmailService(db)  # <--- NUEVO: Instanciamos el servicio
    
    resultados = []
    resultados_correo = []  # <--- NUEVO: Lista para agrupar lo que irá en el correo
    
    # Set para evitar mandar a cancelar al SAT el mismo XML múltiples veces
    uuids_procesados = set()

    for pid in payload.payment_ids:
        try:
            pago_inicial = (
                db.query(models.ReceivableInvoicePayment).filter_by(id=pid).first()
            )
            if not pago_inicial or pago_inicial.estatus == "CANCELADO":
                continue

            # 1. Identificar TODOS los pagos hermanos del mismo REP (Lote)
            if pago_inicial.complemento_uuid and pago_inicial.complemento_uuid not in [
                "PENDIENTE_SAT",
                "RECHAZADO_SAT",
                "NO TIMBRADO",
            ]:
                pagos_hermanos = (
                    db.query(models.ReceivableInvoicePayment)
                    .filter_by(complemento_uuid=pago_inicial.complemento_uuid)
                    .all()
                )
            elif pago_inicial.folio_complemento:
                pagos_hermanos = (
                    db.query(models.ReceivableInvoicePayment)
                    .filter_by(folio_complemento=pago_inicial.folio_complemento)
                    .all()
                )
            else:
                pagos_hermanos = [pago_inicial]

            uuid_lote = pago_inicial.complemento_uuid

            # Si el UUID ya fue procesado en este ciclo, saltamos
            if uuid_lote and uuid_lote in uuids_procesados:
                continue

            # 2. Tomar "fotografía" de los estatus ANTES de llamar al PAC
            estados_previos = {p.id: p.estatus for p in pagos_hermanos}

            estatus_sat_general = "CANCELADO"
            mensaje_sat = "Cancelado Localmente (No timbrado)"

            # 3. Cancelar ante el SAT (Una sola vez por Lote)
            if uuid_lote and uuid_lote not in [
                "PENDIENTE_SAT",
                "RECHAZADO_SAT",
                "NO TIMBRADO",
            ]:
                res = sat_service.cancelar_pago_sat(
                    payment_id=pid, motivo=payload.motivo
                )
                mensaje_sat = res.get("mensaje", "Cancelado en SAT")
                estatus_sat_general = res.get("estado_sat", "CANCELADO")
                uuids_procesados.add(uuid_lote)

                # =====================================================
                # NUEVO: PREPARAMOS LA INFORMACIÓN PARA EL CORREO
                # =====================================================
                if payload.correo_notificacion:
                    # Buscamos la factura base para sacar los RFCs y armar el link del SAT
                    factura_base = db.query(models.ReceivableInvoice).filter_by(id=pago_inicial.invoice_id).first()
                    rfc_emi = getattr(factura_base, "emisor_rfc", None) or "RTX110624KP5"
                    rfc_rec = factura_base.client.rfc if (factura_base and factura_base.client) else "XAXX010101000"
                    
                    link_verificacion = f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx?id={uuid_lote}&re={rfc_emi}&rr={rfc_rec}"
                    
                    resultados_correo.append({
                        "folio": pago_inicial.folio_complemento or f"REP-{pid}",
                        "uuid": uuid_lote,
                        "estatus": estatus_sat_general,
                        "link_sat": link_verificacion
                    })

            # 4. Aplicar Rollback Financiero a TODOS los pagos hermanos
            for pago in pagos_hermanos:
                estado_original = estados_previos.get(pago.id)

                if estado_original in ["CANCELADO", "PROCESO_CANCELACION"]:
                    pago.estatus = estatus_sat_general
                    pago.motivo_cancelacion = payload.motivo
                    continue

                pago.estatus = estatus_sat_general
                pago.motivo_cancelacion = payload.motivo
                pago.fecha_cancelacion = datetime.now()

                invoice = (
                    db.query(models.ReceivableInvoice)
                    .filter_by(id=pago.invoice_id)
                    .with_for_update(of=models.ReceivableInvoice)
                    .first()
                )
                if invoice:
                    invoice.saldo_pendiente = float(
                        invoice.saldo_pendiente or 0
                    ) + float(pago.monto)
                    if invoice.saldo_pendiente >= float(invoice.monto_total or 0):
                        invoice.estatus = models.InvoiceStatus.PENDIENTE
                    else:
                        invoice.estatus = models.InvoiceStatus.PAGO_PARCIAL
                    invoice.updated_by_id = current_user.id

                if pago.cuenta_deposito and str(pago.cuenta_deposito).strip().isdigit():
                    cuenta = (
                        db.query(models.BankAccount)
                        .filter_by(id=int(pago.cuenta_deposito))
                        .with_for_update(of=models.BankAccount)
                        .first()
                    )
                    if cuenta:
                        cuenta.saldo = float(cuenta.saldo or 0) - float(pago.monto)
                        cuenta.updated_by_id = current_user.id

                        reverso = models.BankMovement(
                            bank_account_id=cuenta.id,
                            tipo="egreso",
                            monto=float(pago.monto),
                            concepto=f"Reverso Cancelación REP {pago.complemento_uuid or pago.folio_complemento or pago.id}",
                            referencia=f"CANC-{pago.id}",
                            origen_modulo="CxC",
                            created_by_id=current_user.id,
                            fecha=datetime.now(),
                        )
                        db.add(reverso)

            db.commit()
            resultados.append({"id": pid, "status": "success", "mensaje": mensaje_sat})

        except Exception as e:
            db.rollback()
            resultados.append({"id": pid, "status": "error", "mensaje": str(e)})

    # =====================================================
    # NUEVO: ENVIAR EL CORREO MASIVO DE RESULTADOS
    # =====================================================
    correo_enviado = False
    if payload.correo_notificacion and resultados_correo:
        correo_enviado = email_service.send_cancellation_report(
            correo_destino=payload.correo_notificacion, 
            facturas_data=resultados_correo
        )

    return {
        "status": "success", 
        "resultados": resultados,
        "correo_enviado": correo_enviado
    }
# =========================================================
# SCRIPT SALVAVIDAS: DESTRABAR FACTURAS EN "PAGADA"
# =========================================================
@router.get("/fix-stuck-balances")
def fix_stuck_balances(db: Session = Depends(get_db)):
    """Ejecuta esto 1 vez en tu navegador para devolverle el saldo a la factura atorada"""
    facturas = db.query(models.ReceivableInvoice).all()
    arregladas = 0
    for inv in facturas:
        pagos_validos = (
            db.query(models.ReceivableInvoicePayment)
            .filter(
                models.ReceivableInvoicePayment.invoice_id == inv.id,
                models.ReceivableInvoicePayment.estatus.notin_(
                    ["CANCELADO", "PROCESO_CANCELACION"]
                ),
            )
            .all()
        )

        ncs_aplicadas = (
            db.query(models.ReceivableCreditNote)
            .filter(
                models.ReceivableCreditNote.invoice_id == inv.id,
                models.ReceivableCreditNote.saldo_aplicado == True,
                models.ReceivableCreditNote.record_status != models.RecordStatus.ELIMINADO,
            )
            .all()
        )

        total_pagado = sum(float(p.monto) for p in pagos_validos)
        total_nc = sum(float(nc.monto_total or 0) for nc in ncs_aplicadas)
        saldo_real = max(0.0, float(inv.monto_total or 0) - total_pagado - total_nc)

        if round(float(inv.saldo_pendiente or 0), 2) != round(saldo_real, 2):
            inv.saldo_pendiente = saldo_real
            if saldo_real >= float(inv.monto_total or 0):
                inv.estatus = models.InvoiceStatus.PENDIENTE
            elif saldo_real <= 0.01:
                inv.estatus = models.InvoiceStatus.PAGADO
            else:
                inv.estatus = models.InvoiceStatus.PAGO_PARCIAL
            arregladas += 1

    db.commit()
    return {
        "status": "success",
        "message": f"¡Listo! Se reparó el saldo de {arregladas} facturas.",
    }

@router.get("/receivables/payments/sync-cancellation-status")
def sync_rep_cancellation_status(db: Session = Depends(get_db)):
    """
    MOTOR AUTOMÁTICO DIARIO:
    Busca todos los REPs que están en sala de espera en el SAT ('PROCESO_CANCELACION')
    y vuelve a llamar al PAC para verificar si el cliente ya aceptó o expiró el plazo.
    """
    from app.integrations.sat.payment_service import PaymentComplementService

    sat_service = PaymentComplementService(db)

    # 1. Buscamos todos los cobros locales en Proceso de Cancelación
    pagos_pendientes = (
        db.query(models.ReceivableInvoicePayment)
        .filter(models.ReceivableInvoicePayment.estatus == "PROCESO_CANCELACION")
        .all()
    )

    if not pagos_pendientes:
        return {
            "status": "success",
            "message": "No hay cancelaciones fiscales pendientes de verificar.",
        }

    actualizados = 0

    for pago in pagos_pendientes:
        try:
            # Volvemos a llamar a tu método del PAC
            # El PAC detectará que ya tiene una solicitud previa y regresará el estatus actualizado del SAT
            res = sat_service.cancelar_pago_sat(
                payment_id=pago.id, motivo=pago.motivo_cancelacion or "02"
            )

            estado_sat = res.get("estado_sat")

            # Si el PAC responde que el estatus ya cambió a CANCELADO de forma definitiva
            if estado_sat == "CANCELADO":
                pago.estatus = "CANCELADO"
                actualizados += 1
                logger.info(
                    f"Sincronización Exitosa: El REP con UUID {pago.complemento_uuid} ha sido CANCELADO oficialmente por el SAT."
                )

        except Exception as e:
            logger.error(f"Error al verificar estatus del REP ID {pago.id}: {str(e)}")
            continue

    if actualizados > 0:
        db.commit()

    return {
        "status": "success",
        "total_verificados": len(pagos_pendientes),
        "total_cambiados_a_cancelado": actualizados,
    }


# =========================================================
# SCRIPT DE PRUEBAS: SIMULAR DEMORA DEL SAT
# =========================================================
@router.get("/receivables/force-test-cancel/{folio}")
def force_test_cancel(folio: str, db: Session = Depends(get_db)):
    """Fuerza los pagos de una factura a estado PROCESO_CANCELACION para probar el Cron Job"""
    # 1. Buscar la factura por su folio
    factura = (
        db.query(models.ReceivableInvoice)
        .filter(models.ReceivableInvoice.folio_interno == folio)
        .first()
    )
    if not factura:
        return {"status": "error", "message": f"Factura {folio} no encontrada."}

    # 2. Buscar los pagos de esa factura
    pagos = (
        db.query(models.ReceivableInvoicePayment).filter_by(invoice_id=factura.id).all()
    )
    if not pagos:
        return {
            "status": "error",
            "message": f"La factura {folio} no tiene pagos registrados.",
        }

    # 3. Forzar el estatus simulando que el SAT lo dejó en espera
    count = 0
    for p in pagos:
        p.estatus = "PROCESO_CANCELACION"
        count += 1

    db.commit()
    return {
        "status": "success",
        "message": f"¡Listo! Se forzaron {count} pagos de la factura {folio} a PROCESO_CANCELACION. Ya puedes probar tu tabla y tu Cron Job.",
    }


# =====================================================================
# EXPORTACIÓN DE ESTADOS DE CUENTA INDIVIDUALES (REQUERIMIENTO 3T)
# =====================================================================


@router.get("/export/statement/client/{client_id}")
def export_client_statement_excel(
    client_id: int,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    try:
        data = crud.get_client_statement(db, client_id, start_date, end_date)

        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:

            # 1. Construcción de la tabla (Empezaremos más abajo para dejar espacio al logo)
            df_movs = pd.DataFrame(data["movimientos"])
            start_row = (
                6  # <--- Dejamos 6 filas libres arriba para el Logo y la cabecera
            )

            if not df_movs.empty:
                df_movs = df_movs[
                    [
                        "cliente",
                        "folio",
                        "fecha_emision",
                        "monto",
                        "fecha_vencimiento",
                        "dias_credito",
                        "dias_vencidos",
                        "estado_envio",
                        "estado_pago",
                    ]
                ]

                df_movs.rename(
                    columns={
                        "cliente": "Cliente",
                        "folio": "Folio",
                        "fecha_emision": "Fecha Emisión",
                        "monto": "Monto",
                        "fecha_vencimiento": "Fecha Vencimiento",
                        "dias_credito": "Días Crédito",
                        "dias_vencidos": "Días Vencidos",
                        "estado_envio": "Envío",
                        "estado_pago": "Estatus",
                    },
                    inplace=True,
                )

                fila_total = pd.DataFrame(
                    [
                        {
                            "Cliente": data["empresa"]["nombre"],
                            "Folio": "",
                            "Fecha Emisión": "",
                            "Monto": data["resumen"]["total_adeudo"],
                            "Fecha Vencimiento": "",
                            "Días Crédito": "",
                            "Días Vencidos": "",
                            "Envío": "",
                            "Estatus": "",
                        }
                    ]
                )
                df_final = pd.concat([df_movs, fila_total], ignore_index=True)

                df_final.to_excel(
                    writer,
                    sheet_name="Estado_de_Cuenta",
                    index=False,
                    startrow=start_row,
                )
            else:
                pd.DataFrame(
                    [{"Mensaje": "El cliente no tiene facturas pendientes."}]
                ).to_excel(
                    writer,
                    sheet_name="Estado_de_Cuenta",
                    index=False,
                    startrow=start_row,
                )

            # 2. Formato visual de celdas y LOGO
            worksheet = writer.sheets["Estado_de_Cuenta"]

            # --- INYECCIÓN DEL LOGO ---
            # Ruta al logo físico en tu repositorio
            logo_path = os.path.join(
                os.getcwd(), "app", "templates", "assets", "logo-black.png"
            )

            if os.path.exists(logo_path):
                img = OpenpyxlImage(logo_path)
                # Opcional: Redimensionar la imagen si es muy grande
                img.width = 150
                img.height = 75
                # Colocar el logo en la celda A1
                worksheet.add_image(img, "A1")
            # ---------------------------

            # Escribir la cabecera corporativa junto al logo
            worksheet["D2"] = "ESTADO DE CUENTA"
            worksheet["D3"] = f"Empresa: {data['empresa']['nombre']}"
            worksheet["D4"] = f"RFC: {data['empresa']['rfc']}"

            # Formato de Moneda y Anchos
            for column_cells in worksheet.columns:
                max_length = max(
                    len(str(cell.value))
                    for cell in column_cells
                    if cell.value is not None
                )
                worksheet.column_dimensions[column_cells[0].column_letter].width = (
                    max_length + 2
                )

            for cell in worksheet["D"]:
                if cell.row > start_row + 1:
                    cell.number_format = '"$"#,##0.00'

        output.seek(0)
        rfc_clean = data["empresa"]["rfc"].replace(" ", "")
        filename = f"Edo_Cuenta_{rfc_clean}_{date.today()}.xlsx"

        return StreamingResponse(
            output,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error generando excel: {str(e)}")


import requests
import re
import traceback
from sqlalchemy.orm import Session
from fastapi import APIRouter, Depends, HTTPException
from app.models import models
from app.models.models import RecordStatus, InvoiceStatus
from app.db.database import get_db


@router.get("/receivables/{invoice_id}/verify-sat", response_model=dict)
def verify_receivable_invoice_sat_status(
    invoice_id: int,
    doc_type: Optional[str] = Query(None, description="invoice o credit_note"),
    db: Session = Depends(get_db),
):
    """
    Consulta en TIEMPO REAL el estatus fiscal de un CFDI (o Nota de Crédito)
    directamente en el WebService oficial del SAT y actualiza la BD local.
    """
    nc_target = None
    invoice = None

    if doc_type == "credit_note":
        nc_target = (
            db.query(models.ReceivableCreditNote)
            .filter(
                models.ReceivableCreditNote.id == invoice_id,
                models.ReceivableCreditNote.record_status != RecordStatus.ELIMINADO,
            )
            .first()
        )
        if not nc_target:
            raise HTTPException(
                status_code=404, detail="Nota de Crédito no encontrada en el sistema."
            )
        invoice = nc_target.invoice
    else:
        invoice = (
            db.query(models.ReceivableInvoice)
            .filter(
                models.ReceivableInvoice.id == invoice_id,
                models.ReceivableInvoice.record_status != RecordStatus.ELIMINADO,
            )
            .first()
        )
        if not invoice:
            raise HTTPException(
                status_code=404, detail="Factura no encontrada en el sistema."
            )

    target_obj = nc_target or invoice
    if not target_obj or not target_obj.uuid:
        raise HTTPException(
            status_code=400,
            detail="Este comprobante no cuenta con un UUID (No ha sido timbrado).",
        )

    env_mode = os.getenv("ENVIRONMENT", "PROD").upper()
    suffix = "_qa" if env_mode == "QA" else ""
    rfc_conf = (
        db.query(models.SystemConfig)
        .filter(models.SystemConfig.key == f"empresa_rfc{suffix}")
        .first()
    )
    rfc_default = (
        rfc_conf.value.strip()
        if rfc_conf and rfc_conf.value
        else "RTX110624KP5"
    )

    rfc_emisor = getattr(target_obj, "emisor_rfc", None) or rfc_default
    rfc_receptor = (
        target_obj.client.rfc
        if getattr(target_obj, "client", None)
        else (invoice.client.rfc if invoice and invoice.client else "XAXX010101000")
    )
    total_factura = f"{float(target_obj.monto_total):.2f}"
    uuid_fiscal = target_obj.uuid.strip()

    try:
        url_sat = (
            "https://consultaqr.facturaelectronica.sat.gob.mx/ConsultaCFDIService.svc"
        )
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": "http://tempuri.org/IConsultaCFDIService/Consulta",
        }
        expresion = (
            f"?re={rfc_emisor}&rr={rfc_receptor}&tt={total_factura}&id={uuid_fiscal}"
        )

        soap_envelope = f"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:tem="http://tempuri.org/">
           <soapenv:Header/>
           <soapenv:Body>
              <tem:Consulta>
                 <tem:expresionImpresa><![CDATA[{expresion}]]></tem:expresionImpresa>
              </tem:Consulta>
           </soapenv:Body>
        </soapenv:Envelope>"""

        response = requests.post(
            url_sat, data=soap_envelope, headers=headers, timeout=10
        )
        if response.status_code != 200:
            raise ValueError(
                f"El servidor del SAT respondió con código de error: {response.status_code}"
            )

        response_text = response.text
        estado_match = re.search(r"<.*:Estado>(.*?)</.*:Estado>", response_text)
        codigo_match = re.search(
            r"<.*:CodigoEstatus>(.*?)</.*:CodigoEstatus>", response_text
        )
        cancelable_match = re.search(
            r"<.*:EsCancelable>(.*?)</.*:EsCancelable>", response_text
        )
        estatus_canc_match = re.search(
            r"<.*:EstatusCancelacion>(.*?)</.*:EstatusCancelacion>", response_text
        )

        estado_sat = estado_match.group(1).upper() if estado_match else "DESCONOCIDO"
        codigo_estatus = codigo_match.group(1) if codigo_match else "No recibido"
        es_cancelable = cancelable_match.group(1) if cancelable_match else "No"
        estatus_cancelacion_sat = (
            estatus_canc_match.group(1) if estatus_canc_match else ""
        )
        mensaje_real_sat = (
            estatus_cancelacion_sat if estatus_cancelacion_sat else estado_sat
        )

        if "VIGENTE" in estado_sat:
            target_obj.status_sat = "TIMBRADO"
            if getattr(target_obj, "intentos_cancelacion", 0) > 0:
                target_obj.detalle_sat = "El SAT aún reporta el comprobante como VIGENTE en su WebService."
            else:
                target_obj.detalle_sat = "Vigente"

        elif "CANCELADO" in estado_sat:
            target_obj.status_sat = "CANCELADO"
            target_obj.detalle_sat = mensaje_real_sat
            if hasattr(target_obj, "fecha_cancelacion") and not target_obj.fecha_cancelacion:
                target_obj.fecha_cancelacion = datetime.now()

            if nc_target is not None:
                from app.integrations.sat.credit_note_service import CreditNoteService

                CreditNoteService(db).revertir_descuento_saldo(nc_target)
            else:
                target_obj.estatus = InvoiceStatus.CANCELADO

        db.commit()
        db.refresh(target_obj)

        return {
            "status": "success",
            "invoice_id": target_obj.id,
            "uuid": uuid_fiscal,
            "folio": target_obj.folio_interno,
            "estatus_sat_real": estado_sat,
            "codigo_sat": codigo_estatus,
            "es_cancelable": es_cancelable,
            "base_datos_actualizada": target_obj.status_sat,
            "detalle_sat": getattr(target_obj, "detalle_sat", ""),
            "message": f"Sincronización exitosa. Estatus real en SAT: {estado_sat}.",
        }

    except Exception as e:
        db.rollback()
        print("\n" + "=" * 60)
        print("💥 ERROR AL CONSULTAR WEBSERVICE DEL SAT 💥")
        traceback.print_exc()
        print("=" * 60 + "\n")

        raise HTTPException(
            status_code=500,
            detail=f"Fallo la conexión o el parseo del WebService del SAT: {str(e)}",
        )



import urllib.parse
from lxml import etree


class ChainCancelPayload(BaseModel):
    invoice_ids: List[int]
    correo_notificacion: str
    supervisor_email: str
    supervisor_password: str
    motivo: str = "02"


@router.post(
    "/stamp/chain-cancel-trip", summary="Cancela, verifica en SAT y notifica por correo"
)
def chain_cancel_trip_invoices(
    payload: ChainCancelPayload,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(RequirePermission("finance:cancel_invoice")),
):
    # 1. VALIDACIÓN DE SEGURIDAD HARDCODEADA
    SUPERVISORES_PERMITIDOS = [
        "desarrollosoft@asicomsystems.com.mx",
        "trafico2@3t.com.mx",
        "contabilidad@3t.com.mx",
        "jmartinez@3t.com.mx",
    ]
    CLAVE_AUTORIZACION = "Rapidos3TCancelar!"  # Clave maestra

    email_limpio = payload.supervisor_email.strip().lower()

    if email_limpio not in SUPERVISORES_PERMITIDOS:
        raise HTTPException(
            status_code=403, detail="Usuario no autorizado para aprobar cancelaciones."
        )

    if payload.supervisor_password != CLAVE_AUTORIZACION:
        raise HTTPException(
            status_code=401, detail="Contraseña de autorización incorrecta."
        )

    from app.integrations.sat.billing_service import BillingService
    from app.integrations.email.email_service import EmailService

    sat_service = BillingService(db)
    email_service = EmailService(db)

    resultados_correo = []

    for inv_id in sorted(payload.invoice_ids):
        factura = db.query(models.ReceivableInvoice).filter_by(id=inv_id).first()
        if not factura or not factura.uuid:
            continue

        # FIX 1: Extracción segura de RFCs (Evita valores None en la URL)
        rfc_emisor = getattr(factura, "emisor_rfc", None) or "RTX110624KP5"
        rfc_receptor = (
            factura.client.rfc if factura.client else None
        ) or "XAXX010101000"
        total_str = f"{float(factura.monto_total or 0):.2f}"

        # =========================================================================
        # FIX 3: BÚSQUEDA INSENSIBLE A MAYÚSCULAS/MINÚSCULAS PARA EL SELLO (&fe=)
        # =========================================================================
        fe_param = "00000000"
        xml_path = None
        uuid_clean = factura.uuid.strip()

        # Rutas candidatas a verificar en disco
        candidatos_ruta = [
            factura.xml_url,
            os.path.join(
                os.getcwd(),
                "app",
                "storage",
                "xml_timbrados",
                f"{uuid_clean.upper()}.xml",
            ),
            os.path.join(
                os.getcwd(),
                "app",
                "storage",
                "xml_timbrados",
                f"{uuid_clean.lower()}.xml",
            ),
        ]

        for ruta in candidatos_ruta:
            if ruta and os.path.exists(ruta):
                xml_path = ruta
                break

        # Parseo seguro con lxml
        if xml_path:
            try:
                tree = etree.parse(xml_path)
                root = tree.getroot()
                sello = root.get("Sello")
                if sello:
                    ultimos_8 = sello[-8:]
                    fe_param = urllib.parse.quote(ultimos_8)
            except Exception as e:
                logger.warning(
                    f"No se pudo extraer el Sello del XML ID {factura.id}: {e}"
                )

        # LIGA OFICIAL SAT
        link_verificacion = (
            f"https://verificacfdi.facturaelectronica.sat.gob.mx/default.aspx"
            f"?id={uuid_clean}&re={rfc_emisor}&rr={rfc_receptor}&tt={total_str}&fe={fe_param}"
        )
        # =========================================================================

        estatus_final = "ERROR"

        try:
            # Ejecutar Cancelación al PAC (BillingService resuelve automáticamente Motivo 01 vs 02)
            sat_service.cancelar_factura_sat(
                invoice_id=inv_id,
                motivo=payload.motivo or "02",
                uuid_sustituto=None,
            )
            db.refresh(factura)
            estatus_final = factura.status_sat
            motivo_aplicado = factura.motivo_cancelacion or "02"

            # Auditoría
            log_auditoria = models.AuditLog(
                user_id=current_user.id,
                accion="Autorización de Cancelación SAT",
                tipo_accion="cancelar_cfdi",
                modulo="ReceivableInvoice",
                detalles=(
                    f"Cancelación autorizada por el supervisor: {email_limpio}. "
                    f"UUID Cancelado: {factura.uuid} con Motivo {motivo_aplicado}"
                ),
            )
            db.add(log_auditoria)
            db.commit()

        except HTTPException as he:
            # FIX 2: Rollback explícito para no contaminar la sesión si falla la transacción
            db.rollback()
            if he.status_code == 202:
                estatus_final = "EN PROCESO (SAT DEMORADO)"
            else:
                estatus_final = f"RECHAZADO: {he.detail}"
        except Exception as e:
            # FIX 2: Rollback explícito
            db.rollback()
            estatus_final = "ERROR DE CONEXIÓN"

        resultados_correo.append(
            {
                "folio": factura.folio_interno or f"ID-{factura.id}",
                "uuid": factura.uuid,
                "estatus": estatus_final,
                "link_sat": link_verificacion,
            }
        )

    correo_enviado = False
    if resultados_correo:
        correo_enviado = email_service.send_cancellation_report(
            correo_destino=payload.correo_notificacion, facturas_data=resultados_correo
        )

    return {
        "status": "success",
        "message": "Autorización validada y cadena de cancelación ejecutada.",
        "correo_enviado": correo_enviado,
        "data": resultados_correo,
    }


@router.get("/export/statement/supplier/{supplier_id}")
def export_supplier_statement_excel(
    supplier_id: int,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_active_user),
):
    """
    Exporta el Estado de Cuenta detallado de un Proveedor (Cuentas por Pagar).
    """
    try:
        data = crud.get_supplier_statement(db, supplier_id, start_date, end_date)

        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df_header = pd.DataFrame(
                [
                    {
                        "ESTADO DE CUENTA PROVEEDOR": "Razón Social:",
                        "VALOR": data["empresa"]["nombre"],
                    },
                    {
                        "ESTADO DE CUENTA PROVEEDOR": "RFC:",
                        "VALOR": data["empresa"]["rfc"],
                    },
                    {
                        "ESTADO DE CUENTA PROVEEDOR": "Deuda Total:",
                        "VALOR": f"${data['resumen']['total_adeudo']:,.2f} {data['resumen']['moneda']}",
                    },
                    {
                        "ESTADO DE CUENTA PROVEEDOR": "Fecha de Emisión:",
                        "VALOR": date.today().strftime("%Y-%m-%d"),
                    },
                ]
            )
            df_header.to_excel(
                writer, sheet_name="Estado_de_Cuenta", index=False, startrow=0
            )

            df_movs = pd.DataFrame(data["movimientos"])
            if not df_movs.empty:
                df_movs.rename(
                    columns={
                        "folio": "Folio / Factura",
                        "fecha_emision": "Fecha de Emisión",
                        "fecha_vencimiento": "Fecha de Vencimiento",
                        "dias_credito": "Días de Crédito",
                        "dias_vencidos": "Días Vencidos",
                        "monto_total": "Monto Original",
                        "saldo_pendiente": "Saldo Pendiente",
                        "estatus": "Estatus de Pago",
                    },
                    inplace=True,
                )

                df_movs.to_excel(
                    writer,
                    sheet_name="Estado_de_Cuenta",
                    index=False,
                    startrow=df_header.shape[0] + 2,
                )
            else:
                pd.DataFrame(
                    [{"Mensaje": "No hay deudas con este proveedor en el periodo."}]
                ).to_excel(
                    writer,
                    sheet_name="Estado_de_Cuenta",
                    index=False,
                    startrow=df_header.shape[0] + 2,
                )

            worksheet = writer.sheets["Estado_de_Cuenta"]
            for column_cells in worksheet.columns:
                max_length = max(
                    len(str(cell.value))
                    for cell in column_cells
                    if cell.value is not None
                )
                worksheet.column_dimensions[column_cells[0].column_letter].width = (
                    max_length + 2
                )

        output.seek(0)

        rfc_clean = data["empresa"]["rfc"].replace(" ", "")
        filename = f"Edo_Cuenta_Prov_{rfc_clean}_{date.today()}.xlsx"

        return StreamingResponse(
            output,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, detail=f"Error generando estado de cuenta: {str(e)}"
        )
