"""
brain — the per-stock confidence state machine (BRAIN_MVP).

Sits ON TOP of the EOD scanner and live depth layer; it does not rewrite them.
States: CANDIDATE -> WATCHING -> FLAGGED, with COOLING/EXPIRED decay sinks.
EOD gates (a stock only enters the lifecycle if its EOD signature crosses the
discovery threshold); live depth CONFIRMS or DECAYS already-gated stocks. Live
depth alone never promotes. Highest state is FLAGGED = "high-conviction watch
candidate", NEVER "confirmed manipulation". EOD and live evidence are kept
separate on every record — never collapsed into one opaque number.

The state STORE lives in db.py (stock_state, state_transitions). This package
holds the ENGINES (promote / confirm / decay) and keeps scoring math pure.
"""
