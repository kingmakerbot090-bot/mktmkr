"""
structural — ownership/structural data layer (STRUCTURAL_MVP).

Ingests quarterly shareholding + corporate events from public filings into the
store; the operability signal (Phase 3) reads ONLY from those tables and becomes
the pipeline's FRONT GATE. Scrapers write tables; analysis reads tables — no
live scraping in any signal path.

Framing: operability = "structurally cheap to operate", which describes
thousands of legitimate promoter-led companies. It is a WATCH-POOL filter,
never a suspicion label. Quarterly data is STALE BY DESIGN — every row is
quarter-tagged.
"""
