import { useEffect, useMemo, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  AlertCircle,
  Check,
  FileSignature,
  Loader2,
  ReceiptText,
} from "lucide-react";
import { toast } from "sonner";
import axiosClient from "@/api/axiosClient";
import { API_ORIGIN } from "@/lib/apiConfig";
import type { ReceivableInvoice } from "@/features/receivables/types";

interface CreateCreditNoteModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoice: ReceivableInvoice | null;
  onSuccess?: () => Promise<void> | void;
}

export function CreateCreditNoteModal({
  open,
  onOpenChange,
  invoice,
  onSuccess,
}: CreateCreditNoteModalProps) {
  const [captureMode, setCaptureMode] = useState<"total" | "subtotal">("total");
  const [inputAmount, setInputAmount] = useState<string>("");
  const [aplicarIva, setAplicarIva] = useState<boolean>(true);
  const [aplicarRetencion, setAplicarRetencion] = useState<boolean>(false);
  const [tipoRelacion, setTipoRelacion] = useState<string>("01");
  const [formaPago, setFormaPago] = useState<string>("15");
  const [concepto, setConcepto] = useState<string>("");
  const [tipoCambio, setTipoCambio] = useState<string>("1");
  const [isSubmitting, setIsSubmitting] = useState<boolean>(false);

  const inv = invoice as any;

  const saldoPendienteActual = useMemo(
    () => Math.round(Number(inv?.saldo_pendiente || 0) * 100) / 100,
    [inv],
  );

  const saldoDisponible = useMemo(() => {
    const montoTotal = Number(inv?.monto_total || 0);
    const ncsActivas = Array.isArray(inv?.credit_notes)
      ? inv.credit_notes.reduce((acc: number, nc: any) => {
          const st = String(nc?.status_sat || "").toUpperCase();
          return nc?.uuid && st !== "CANCELADO" && st !== "ERROR_SAT"
            ? acc + (Number(nc.monto_total) || 0)
            : acc;
        }, 0)
      : 0;
    return Math.max(0, Math.round((montoTotal - ncsActivas) * 100) / 100);
  }, [inv]);

  const moneda = useMemo(
    () =>
      String(inv?.moneda || "MXN")
        .split(".")
        .pop()
        ?.toUpperCase() || "MXN",
    [inv],
  );

  // Detectar si la factura origen usó IVA 8% (frontera) o 16%
  const tasaIva = useMemo(() => {
    const sub = Number(inv?.subtotal || 0);
    const iva = Number(inv?.iva || 0);
    if (sub > 0 && iva > 0) {
      const ratio = iva / sub;
      if (ratio >= 0.075 && ratio <= 0.085) return 0.08;
    }
    return 0.16;
  }, [inv]);

  useEffect(() => {
    if (open && inv) {
      const hasIva = Number(inv.iva || 0) > 0;
      const hasRet = Number(inv.retenciones || 0) > 0;
      setAplicarIva(hasIva);
      setAplicarRetencion(hasRet);
      setCaptureMode("total");
      const sugerido =
        saldoPendienteActual > 0
          ? Math.min(saldoPendienteActual, saldoDisponible)
          : saldoDisponible;
      setInputAmount(sugerido > 0 ? sugerido.toFixed(2) : "");
      setTipoRelacion("01");
      setFormaPago(saldoPendienteActual > 0 ? "15" : "17");
      setConcepto(
        `BONIFICACIÓN / DESCUENTO APLICADO A FACTURA ${inv.folio_interno || inv.folio || ""}`.trim(),
      );

      if (moneda !== "MXN") {
        axiosClient
          .get("/api/sat/exchange-rate")
          .then(({ data }) => {
            if (data?.tipo_cambio) setTipoCambio(String(data.tipo_cambio));
          })
          .catch(() => setTipoCambio(""));
      } else {
        setTipoCambio("1");
      }
    }
  }, [open, inv, saldoDisponible, moneda]);

  const breakdown = useMemo(() => {
    const raw = parseFloat(inputAmount);
    if (!Number.isFinite(raw) || raw <= 0) {
      return { subtotal: 0, iva: 0, retenciones: 0, total: 0 };
    }

    const calcFromSub = (s: number) => {
      const subClean = Math.round(s * 100) / 100;
      const ivaCalc = aplicarIva
        ? Math.round(subClean * tasaIva * 100) / 100
        : 0;
      const retCalc = aplicarRetencion
        ? Math.round(subClean * 0.04 * 100) / 100
        : 0;
      const totalCalc = Math.round((subClean + ivaCalc - retCalc) * 100) / 100;
      return {
        subtotal: subClean,
        iva: ivaCalc,
        retenciones: retCalc,
        total: totalCalc,
      };
    };

    if (captureMode === "subtotal") {
      return calcFromSub(raw);
    }

    // Modo "Por Total Neto": si liquida el 100% exacto de la factura original con los mismos impuestos, usar su subtotal exacto
    const origTotal = Number(inv?.monto_total || 0);
    const origSub = Number(inv?.subtotal || 0);
    const origHasIva = Number(inv?.iva || 0) > 0;
    const origHasRet = Number(inv?.retenciones || 0) > 0;

    if (
      Math.abs(raw - origTotal) < 0.01 &&
      origSub > 0 &&
      aplicarIva === origHasIva &&
      aplicarRetencion === origHasRet
    ) {
      return calcFromSub(origSub);
    }

    const factor =
      1 + (aplicarIva ? tasaIva : 0) - (aplicarRetencion ? 0.04 : 0);
    const baseSub = Math.round((raw / factor) * 100) / 100;

    // Evaluar ajuste de ±1 centavo para cuadrar exacto el neto sin exceder saldo por redondeo
    const candidates = [
      baseSub,
      Math.round((baseSub - 0.01) * 100) / 100,
      Math.round((baseSub + 0.01) * 100) / 100,
    ]
      .filter((c) => c > 0)
      .map(calcFromSub);

    const exactMatch = candidates.find((c) => Math.abs(c.total - raw) < 0.001);
    if (exactMatch) return exactMatch;

    if (raw <= saldoDisponible + 0.001) {
      const safeUnder = candidates.find(
        (c) => c.total <= saldoDisponible + 0.001,
      );
      if (safeUnder) return safeUnder;
    }

    return candidates[0] || { subtotal: 0, iva: 0, retenciones: 0, total: 0 };
  }, [
    inputAmount,
    captureMode,
    aplicarIva,
    aplicarRetencion,
    tasaIva,
    inv,
    saldoDisponible,
  ]);

  const exceedsBalance = breakdown.total > saldoDisponible + 0.01;
  const invalidAmount = breakdown.subtotal <= 0 || breakdown.total <= 0;

  const formatMoney = (val: number) =>
    new Intl.NumberFormat("es-MX", {
      style: "currency",
      currency: moneda === "USD" ? "USD" : "MXN",
      minimumFractionDigits: 2,
    }).format(val || 0);

  const handleStampCreditNote = async () => {
    if (!inv?.id || invalidAmount || exceedsBalance) return;
    if (moneda !== "MXN" && (!tipoCambio || Number(tipoCambio) <= 1)) {
      toast.error("Ingresa un Tipo de Cambio válido mayor a 1 para USD.");
      return;
    }

    setIsSubmitting(true);
    const toastId = toast.loading(
      "Sellando y timbrando Nota de Crédito (CFDI Egreso) ante el SAT...",
    );

    try {
      const { data } = await axiosClient.post("/api/sat/stamp/credit-note", {
        invoice_id: Number(inv.id),
        subtotal: breakdown.subtotal,
        aplicar_iva: aplicarIva,
        aplicar_retencion: aplicarRetencion,
        tipo_relacion: tipoRelacion,
        forma_pago: formaPago,
        metodo_pago: "PUE",
        concepto: concepto.trim(),
        clave_prod_serv: "84111506",
        clave_unidad: "ACT",
        tipo_cambio: moneda !== "MXN" ? Number(tipoCambio) : 1,
      });

      toast.success(data?.message || "Nota de Crédito timbrada exitosamente.", {
        id: toastId,
      });

      if (data?.data?.pdf_url) {
        const pdfUrl = String(data.data.pdf_url).startsWith("http")
          ? data.data.pdf_url
          : `${API_ORIGIN || ""}${data.data.pdf_url}`;
        window.open(pdfUrl, "_blank");
      }

      onOpenChange(false);
      if (onSuccess) await onSuccess();
    } catch (error: any) {
      const detail = error.response?.data?.detail;
      const msg =
        typeof detail === "string"
          ? detail
          : "No se pudo timbrar la Nota de Crédito.";
      toast.error("Error al emitir Nota de Crédito", {
        id: toastId,
        description: msg,
      });
    } finally {
      setIsSubmitting(false);
    }
  };

  if (!inv) return null;

  return (
    <Dialog
      open={open}
      onOpenChange={(val) => {
        if (!isSubmitting) onOpenChange(val);
      }}
    >
      <DialogContent className="w-[95vw] sm:max-w-xl max-h-[92vh] overflow-y-auto p-0 border-none shadow-2xl rounded-2xl bg-white dark:bg-slate-950">
        <DialogHeader className="p-6 bg-slate-50 dark:bg-slate-900 border-b border-slate-200 dark:border-white/10">
          <div className="flex items-center gap-3">
            <div className="w-11 h-11 rounded-xl bg-indigo-100 dark:bg-indigo-900/40 flex items-center justify-center border border-indigo-200 dark:border-indigo-700/40">
              <ReceiptText className="h-5 w-5 text-indigo-600 dark:text-indigo-400" />
            </div>
            <div>
              <DialogTitle className="text-lg font-black uppercase tracking-tight text-slate-900 dark:text-white">
                Emitir Nota de Crédito (CFDI Egreso)
              </DialogTitle>
              <DialogDescription className="text-xs font-medium text-slate-500 dark:text-slate-400">
                Uso CFDI <b className="text-indigo-600">G02</b> • Descuenta el
                saldo por cobrar sin afectar bancos.
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <div className="p-6 space-y-5">
          {/* RESUMEN FACTURA ORIGEN */}
          <div className="p-4 rounded-xl bg-slate-50 dark:bg-slate-900/70 border border-slate-200 dark:border-slate-800 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-black uppercase tracking-widest text-slate-400">
                Factura Origen Relacionada
              </span>
              <Badge className="bg-indigo-100 text-indigo-700 dark:bg-indigo-900/40 dark:text-indigo-300 font-mono text-xs border-none">
                {inv.folio_interno || inv.folio}
              </Badge>
            </div>
            <p className="text-sm font-black text-slate-800 dark:text-white uppercase truncate">
              {inv.client?.razon_social || inv.cliente}
            </p>
            <p className="text-[11px] font-mono text-slate-500 break-all">
              UUID: {inv.uuid}
            </p>
            <div className="pt-2 border-t border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <span className="text-xs font-bold text-slate-500">
                Saldo Insoluto Disponible:
              </span>
              <span className="font-mono text-base font-black text-emerald-600 dark:text-emerald-400">
                {formatMoney(saldoDisponible)} {moneda}
              </span>
            </div>
          </div>

          {/* MODO DE CAPTURA E IMPORTE */}
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <Label className="text-xs font-black uppercase tracking-wider text-slate-700 dark:text-slate-300">
                Importe de la Nota de Crédito
              </Label>
              <div className="flex items-center gap-1 bg-slate-100 dark:bg-slate-800 p-1 rounded-lg">
                <button
                  type="button"
                  onClick={() => setCaptureMode("total")}
                  className={`px-2.5 py-1 rounded text-[10px] font-black uppercase transition-all ${
                    captureMode === "total"
                      ? "bg-white dark:bg-slate-950 text-indigo-600 shadow-sm"
                      : "text-slate-500"
                  }`}
                >
                  Por Total Neto
                </button>
                <button
                  type="button"
                  onClick={() => setCaptureMode("subtotal")}
                  className={`px-2.5 py-1 rounded text-[10px] font-black uppercase transition-all ${
                    captureMode === "subtotal"
                      ? "bg-white dark:bg-slate-950 text-indigo-600 shadow-sm"
                      : "text-slate-500"
                  }`}
                >
                  Por Subtotal
                </button>
              </div>
            </div>

            <div className="flex gap-2">
              <Input
                type="number"
                step="0.01"
                min="0.01"
                value={inputAmount}
                onChange={(e) => setInputAmount(e.target.value)}
                placeholder="0.00"
                className="font-mono font-bold text-base h-11"
              />
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  setCaptureMode("total");
                  setInputAmount(saldoDisponible.toFixed(2));
                }}
                className="h-11 text-xs font-black uppercase tracking-wider shrink-0"
              >
                <Check className="w-3.5 h-3.5 mr-1.5 text-indigo-500" />
                100% Saldo
              </Button>
            </div>

            {/* CHECKBOXES DE IMPUESTOS */}
            <div className="flex flex-wrap items-center gap-5 pt-1">
              <label className="flex items-center gap-2 text-xs font-bold text-slate-700 dark:text-slate-300 cursor-pointer">
                <Checkbox
                  checked={aplicarIva}
                  onCheckedChange={(v) => setAplicarIva(Boolean(v))}
                />
                Desglosar IVA ({Math.round(tasaIva * 100)}%)
              </label>

              <label className="flex items-center gap-2 text-xs font-bold text-slate-700 dark:text-slate-300 cursor-pointer">
                <Checkbox
                  checked={aplicarRetencion}
                  onCheckedChange={(v) => setAplicarRetencion(Boolean(v))}
                />
                Aplicar Retención IVA (4%)
              </label>
            </div>
          </div>

          {/* PARÁMETROS SAT */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div className="space-y-1.5">
              <Label className="text-[11px] font-black uppercase tracking-wider text-slate-600 dark:text-slate-400">
                Tipo de Relación SAT
              </Label>
              <Select value={tipoRelacion} onValueChange={setTipoRelacion}>
                <SelectTrigger className="h-10 text-xs font-bold">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="01" className="text-xs font-bold">
                    01 - Nota de crédito de doctos. relacionados
                  </SelectItem>
                  <SelectItem value="03" className="text-xs font-bold">
                    03 - Devolución de mercancía / servicio previo
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-1.5">
              <Label className="text-[11px] font-black uppercase tracking-wider text-slate-600 dark:text-slate-400">
                Forma de Pago SAT (PUE)
              </Label>
              <Select value={formaPago} onValueChange={setFormaPago}>
                <SelectTrigger className="h-10 text-xs font-bold">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="15" className="text-xs font-bold">
                    15 - Condonación (Descuento en saldo)
                  </SelectItem>
                  <SelectItem value="17" className="text-xs font-bold">
                    17 - Compensación
                  </SelectItem>
                  <SelectItem value="27" className="text-xs font-bold">
                    27 - A satisfacción del acreedor
                  </SelectItem>
                  <SelectItem value="03" className="text-xs font-bold">
                    03 - Transferencia electrónica
                  </SelectItem>
                  <SelectItem value="01" className="text-xs font-bold">
                    01 - Efectivo
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          {moneda !== "MXN" && (
            <div className="space-y-1.5">
              <Label className="text-[11px] font-black uppercase tracking-wider text-slate-600 dark:text-slate-400">
                Tipo de Cambio DOF ({moneda} a MXN)
              </Label>
              <Input
                type="number"
                step="0.0001"
                value={tipoCambio}
                onChange={(e) => setTipoCambio(e.target.value)}
                placeholder="Ej. 20.1500"
                className="font-mono font-bold text-xs h-10"
              />
            </div>
          )}

          <div className="space-y-1.5">
            <Label className="text-[11px] font-black uppercase tracking-wider text-slate-600 dark:text-slate-400">
              Concepto Fiscal en el CFDI
            </Label>
            <Input
              value={concepto}
              onChange={(e) => setConcepto(e.target.value)}
              maxLength={250}
              placeholder="Motivo o descripción del descuento / bonificación"
              className="text-xs font-bold h-10"
            />
          </div>

          {/* PREVISUALIZACIÓN MATEMÁTICA SAT */}
          <div className="p-4 rounded-xl bg-indigo-50/60 dark:bg-indigo-950/20 border border-indigo-100 dark:border-indigo-900/40 space-y-2">
            <div className="flex justify-between text-xs font-bold text-slate-600 dark:text-slate-400">
              <span>Subtotal CFDI:</span>
              <span className="font-mono">
                {formatMoney(breakdown.subtotal)}
              </span>
            </div>
            <div className="flex justify-between text-xs font-bold text-slate-600 dark:text-slate-400">
              <span>IVA ({Math.round(tasaIva * 100)}%):</span>
              <span className="font-mono">{formatMoney(breakdown.iva)}</span>
            </div>
            {aplicarRetencion && (
              <div className="flex justify-between text-xs font-bold text-rose-600">
                <span>Retención IVA (4%):</span>
                <span className="font-mono">
                  -{formatMoney(breakdown.retenciones)}
                </span>
              </div>
            )}
            <div className="pt-2 border-t border-indigo-200/70 dark:border-indigo-800/50 flex justify-between items-center">
              <span className="text-xs font-black uppercase tracking-wider text-indigo-950 dark:text-indigo-200">
                Total Nota de Crédito:
              </span>
              <span className="font-mono text-lg font-black text-indigo-700 dark:text-indigo-300">
                {formatMoney(breakdown.total)}
              </span>
            </div>
            <div className="flex justify-between text-[11px] font-bold text-slate-500 pt-1">
              <span>Nuevo saldo de la factura tras timbrar:</span>
              <span className="font-mono text-emerald-600 font-black">
                {formatMoney(Math.max(0, saldoDisponible - breakdown.total))}
              </span>
            </div>
          </div>

          {exceedsBalance && (
            <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 flex items-center gap-2 text-xs font-bold text-rose-700">
              <AlertCircle className="h-4 w-4 shrink-0" />
              El total de la Nota de Crédito supera el saldo pendiente
              disponible de la factura.
            </div>
          )}
        </div>

        <DialogFooter className="p-4 bg-slate-50 dark:bg-slate-900 border-t border-slate-200 dark:border-white/10 flex gap-2">
          <Button
            type="button"
            variant="ghost"
            disabled={isSubmitting}
            onClick={() => onOpenChange(false)}
            className="text-xs font-black uppercase tracking-widest"
          >
            Cancelar
          </Button>
          <Button
            type="button"
            disabled={
              isSubmitting ||
              invalidAmount ||
              exceedsBalance ||
              !concepto.trim()
            }
            onClick={handleStampCreditNote}
            className="bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-black uppercase tracking-widest px-6"
          >
            {isSubmitting ? (
              <Loader2 className="h-4 w-4 mr-2 animate-spin" />
            ) : (
              <FileSignature className="h-4 w-4 mr-2" />
            )}
            Timbrar Nota de Crédito
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
