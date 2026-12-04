"""
MVS Sales Intelligence — data model (Admin-only Sales Intelligence module).

Additive only. New tables are auto-created by Base.metadata.create_all (imported
in main.py before create_all, like homework_models / push_models).

Design rules (from the spec):
- Source facts are IMMUTABLE. Paid amounts, invoice numbers, timestamps from the
  uploaded export are stored verbatim and never edited in place. Corrections go to
  SalesAdjustment (controlled), never by mutating SalesTransaction.
- Money is stored in INTEGER MINOR UNITS (paise) — never binary float — so sums are
  decimal-safe. Display divides by 100.
- `paid_amount_minor` = source-reported "Paid Amount" (NOT gross/net revenue).
- Idempotency: a stable composite source line key (invoice + item id) + a DB unique
  constraint prevents double-counting on re-upload.
"""
from sqlalchemy import (Column, Integer, BigInteger, String, Text, Boolean,
                        DateTime, Date, ForeignKey, func, UniqueConstraint, Index)
from database import Base


class SalesImport(Base):
    __tablename__ = "sales_imports"
    id              = Column(Integer, primary_key=True)
    original_filename = Column(String(300))
    file_checksum   = Column(String(80), index=True)   # sha256 of raw bytes — exact dup upload detection
    encoding        = Column(String(40), default="")   # detected (utf-16-le / utf-8 / ...)
    delimiter       = Column(String(12), default="")   # detected (tab / comma / semicolon)
    uploaded_by     = Column(String(120), default="")  # admin name/user_id
    uploaded_at     = Column(DateTime, default=func.now(), index=True)
    period_start    = Column(DateTime, nullable=True)  # earliest purchase_at in file
    period_end      = Column(DateTime, nullable=True)  # latest purchase_at in file
    currency        = Column(String(8), default="")
    total_rows      = Column(Integer, default=0)
    imported_rows   = Column(Integer, default=0)
    duplicate_rows  = Column(Integer, default=0)       # already-imported (skipped)
    rejected_rows   = Column(Integer, default=0)
    warning_rows    = Column(Integer, default=0)
    status          = Column(String(24), default="pending")  # pending|committed|failed|rolled_back
    summary_json    = Column(Text, nullable=True)      # non-sensitive aggregate only (no PII)


class SalesTransaction(Base):
    __tablename__ = "sales_transactions"
    id                 = Column(Integer, primary_key=True)
    source_system      = Column(String(60), default="purchase_export")
    source_invoice_no  = Column(String(120), index=True)
    source_line_key    = Column(String(260), index=True)   # composite identity (invoice|item_id) — unique
    source_item_id     = Column(String(120), default="", index=True)
    source_item_label  = Column(String(300), default="")   # original batch label (audit — never rewritten)
    internal_batch_id  = Column(Integer, nullable=True, index=True)  # mapped Batch.id (nullable = Unmapped)
    currency           = Column(String(8), default="INR")
    paid_amount_minor  = Column(BigInteger, default=0)      # paise (source Paid Amount * 100)
    purchase_at        = Column(DateTime, nullable=True, index=True)   # IST-local (export time)
    start_at           = Column(DateTime, nullable=True)
    expires_at         = Column(DateTime, nullable=True)
    refund_status      = Column(String(40), default="")     # blank in sample — "not supplied"
    # PII — restricted to authorized Admin detail views only; never in aggregates/exports by default.
    buyer_name         = Column(String(200), default="")
    buyer_phone        = Column(String(40), default="")
    buyer_email        = Column(String(200), default="")
    buyer_state        = Column(String(80), default="")
    buyer_district     = Column(String(80), default="")
    import_id          = Column(Integer, ForeignKey("sales_imports.id"), index=True)
    source_row_number  = Column(Integer, default=0)
    validation_status  = Column(String(20), default="valid")   # valid | warning | low_amount | review
    validation_note    = Column(String(300), default="")
    created_at         = Column(DateTime, default=func.now())
    __table_args__ = (
        UniqueConstraint("source_line_key", name="uq_sales_txn_line_key"),
        Index("ix_sales_txn_batch_date", "internal_batch_id", "purchase_at"),
    )


class SalesBatchMapping(Base):
    __tablename__ = "sales_batch_mappings"
    id                   = Column(Integer, primary_key=True)
    source_item_id       = Column(String(120), nullable=True, index=True)
    normalized_source_label = Column(String(300), index=True)   # lowercased/trimmed label
    source_item_label    = Column(String(300), default="")      # original (display)
    internal_batch_id    = Column(Integer, nullable=True)       # nullable = explicitly Unmapped
    active               = Column(Boolean, default=True)
    mapping_status       = Column(String(24), default="auto")   # auto | confirmed | unmapped
    effective_from       = Column(Date, nullable=True)
    effective_to         = Column(Date, nullable=True)
    created_by           = Column(String(120), default="")
    updated_by           = Column(String(120), default="")
    created_at           = Column(DateTime, default=func.now())
    updated_at           = Column(DateTime, default=func.now(), onupdate=func.now())


class SalesAlert(Base):
    __tablename__ = "sales_alerts"
    id              = Column(Integer, primary_key=True)
    alert_type      = Column(String(40), index=True)   # low_amount | unmapped | stale_import | duplicate_conflict | ...
    severity        = Column(String(16), default="info")  # info | warning | critical
    period          = Column(String(60), default="")
    related_batch_id = Column(Integer, nullable=True)
    related_txn_id  = Column(Integer, nullable=True)
    title           = Column(String(200), default="")
    details_json    = Column(Text, nullable=True)        # non-sensitive
    dedupe_key      = Column(String(200), index=True)    # avoid repeat alerts for same unchanged condition
    status          = Column(String(20), default="open") # open | acknowledged
    acknowledged_by = Column(String(120), default="")
    acknowledged_at = Column(DateTime, nullable=True)
    created_at      = Column(DateTime, default=func.now(), index=True)


class SalesAdjustment(Base):
    __tablename__ = "sales_adjustments"
    id              = Column(Integer, primary_key=True)
    transaction_id  = Column(Integer, ForeignKey("sales_transactions.id"), index=True)
    adjustment_amount_minor = Column(BigInteger, default=0)
    reason          = Column(String(400), default="")
    created_by      = Column(String(120), default="")
    created_at      = Column(DateTime, default=func.now())
