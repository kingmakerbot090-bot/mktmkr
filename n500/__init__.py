"""
n500 — runner around n500_scanner.py (the pure spike/value/momentum logic).

A MOMENTUM/INTEREST scanner: liquid Nifty-500 names with a volume spike, real
traded value, and price currently above yesterday's close. Sibling of the
manipulation screener — shares the data layer (bhavcopy, auth, db) but has its
own modules, its own tables (n500_shortlist / n500_hits), and does NOT feed the
manipulation brain/state machine.
"""
