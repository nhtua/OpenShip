"""Named services the one continuing conversation graph composes.

Each module owns the ledger transitions for one stage and returns only
serializable deltas: nodes never hold a client, a credential, a database
handle or a live claim, and the graph never builds a second execution engine
behind them.
"""
