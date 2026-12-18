# Usage continuity after a verified XHTTP counter rollover

The V1 collector normally requires exact agreement with the legacy authoritative
period totals. It still rejects unexpected discrepancies. A narrowly scoped
exception allows a **nonnegative shortfall** for a single existing mapped account
after a verified XHTTP counter-generation change, between samples at most three
minutes apart. A shortfall may be at most **10 MiB** or **0.1% of that account's
current billing-period total**; meeting either limit is enough. A shortfall
exceeding both limits is rejected. Any new identity, same-generation counter
decrease, different source, or unrelated account discrepancy also fails closed.

The collector stores the shortfall as an audited unallocated time interval. It
still reconciles period totals exactly, preserving original hour and source
measurements without assigning the shortfall to an hour. Preview workbooks leave
intersecting hours blank and annotate affected intervals. Weekly measured totals
exclude those unallocated bytes; billing-period totals include them. Replaying
the same sample does not add a second entry.

The first qualifying sample creates the compatible gap ledger and view in the
collector's staged database copy, before validation and atomic replacement.
No manual change to the distributed schema file is needed, and an existing gap
ledger is reused. Fresh installs and routine upgrades ship the same code. This
does not reconstruct earlier outages or import any server-specific traffic data.

Before any database-level recovery or rollback, back up the actual ledger.
If a ledger already contains gap records, keep a version of the reporting code
that recognizes them: downgrading the code without reviewing the ledger can hide
coverage notes, and restoring an earlier ledger would discard later samples.
