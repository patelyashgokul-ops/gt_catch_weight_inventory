# Catch-Weight Inventory

Golok Technology  |  Odoo 20 Community  |  OPL-1  |  Support: patelyash.gokul@gmail.com

Standard Odoo remains authoritative for pieces, reservations and valuation.
Actual weight is independently measured; nominal KG per piece is a comparison,
never a measurement or automatic conversion. This addon requires PostgreSQL 15+
and the standard Stock and Discuss/Mail dependencies. Install on a tested backup,
update the apps list and install Catch-Weight Inventory. PDF delivery slips require
the PDF renderer supported by the installed Odoo server.

## Set up people and products

Assign Catch-Weight Operator to staff who measure and submit requests; Supervisor
adds investigation/physical counts; Manager approves and posts; Auditor can read
reports without operational write access. A requester and a different active
company-authorized Manager are the minimum independent approval setup. The assigned
manager cannot approve their own request. Select the correct company in Odoo before
starting. Access to a menu never substitutes for server permissions.

Under Catch-Weight > Configuration, create a company/product configuration. Use a
stock-managed product with the exact standard Units UoM. Choose KG or LB for product
display, display rounding and nominal KG per piece. Select the actual measurement's
Weight Unit explicitly on each operation (the initial input unit is KG); changing
display settings does not convert an entered number. Tolerance bounds are always KG
per piece; choose blocking or independent exception approval. One pound is exactly
0.45359237 KG; internal balances retain nine decimal places. Nominal weight,
tolerance and identity settings cannot be changed after operational history exists.

Request pending activation. Under Operations > Opening Balances, prepare a request
with an independent reviewer. Odoo pieces are discovered by exact location, lot and
package. Independently measure each opening identity, submit, have the assigned
manager approve, then post. Resolve pending standard counts, unsupported identities
or negative stock first. Posting records the opening weight and activation without
changing existing standard pieces. Zero-stock activation needs no invented weight.

## Daily operations

1. **Receipts:** enter executed pieces and actual measured weight on each detailed
   operation. Select the correct lot/serial and destination package, then validate.
2. **Deliveries:** measure dispatch weight independently. Available pieces and weight
   must both cover the exact source location/lot/package. Reservation remains in
   pieces. Never estimate reserved or unreserved actual weight from an average.
3. **Internal transfers:** record the weight measured for that movement. Source and
   destination balances change together; the company net weight change is zero.
4. **Lots and serials:** keep each lot/package identity separate. A serial has one
   piece and its own actual measured weight. A pooled lot average does not prove
   the weight of an individual untracked piece.
5. **Packages:** use supported standard detailed movements with exact source and
   destination packages. Reports show catch-weight net content only, excluding
   ordinary products and packaging tare. Standalone repacking/nesting is unsupported.
6. **Partial operations/backorders:** measure only executed pieces. Residual demand
   and the backorder require their own measurement and eligible approval.
7. **Customer/vendor returns:** use the standard return linked to the original
   movement. Measure returned weight independently and preserve original allocation.
   A partial return has no fabricated individual original weight. Full-event return
   differences require the existing independent exception workflow where eligible.
8. **Scrap:** use supported scrap with actual measurement and exact stock identity.
   Scrap consumes stock and is not included in internal available stock.

## Reconcile and correct

Operations > Stock Reconciliation captures immutable system evidence: standard
pieces, ledger pieces, stored KG and ledger KG. System integrity and physical
counting are separate. A supervisor records independently counted pieces and
measured weight. A count is evidence at its timestamp, not proof of today's stock.
Stock changes stale the snapshot. Missing balances or inconsistent history require
investigation; reports never repair them automatically.

Use Inventory Adjustments for a fresh measured count. A dual adjustment changes
standard pieces through Odoo's normal inventory process and separately posts the
measured weight difference. A weight-only correction changes actual weight without
changing pieces, valuation or accounting. A compensating weight correction is a
new independently approved measured request linked to the eligible original;
posted history is never erased. Enter an actionable reason, prepare, measure,
submit, obtain independent approval and post. An approval is not automatic posting.

Review > Weight Exceptions opens the original secured workflow. Tolerance and
eligible return discrepancies may be reviewed. Integrity failures cannot be
overridden. Changed quantities, identities, measurements, configuration or stock
invalidate affected approval snapshots. Reprepare and remeasure rather than reuse
stale approval. Private evidence remains attached to its authorized request.

## Dashboard, reports and delivery slips

Dashboard / Stock Register separates current stock, historical movements and the
operational queue. Company, warehouse, internal location, product, category, lot
and package narrow applicable data. Apply filters explicitly; Reset returns to
the active company. Picker lists are capped at 500 accessible records. Posting
dates are interpreted in your Odoo timezone, including the full selected end day.
Dates and movement type affect ledger statistics, not current balance figures.
Historical point-in-time inventory reconstruction is not provided.

Physical pieces exclude additional reservation counts. Current expected weight
uses current nominal configuration; historical expected weight uses posted
snapshots. Average KG per piece is descriptive, not an allocation or scale reading.
Missing actual weight appears as Unknown with an integrity warning. Known-weight
subtotals are incomplete when that warning is present. Distribution totals cover
internal storage/staging identities exactly once, with outside-warehouse locations
identified separately. Current balance status is not a physical reconciliation.

Reporting > Stock Movements and Weight Variance provide standard Odoo search,
grouping, pivot and graph views. Total absolute variance retains offsetting positive
and negative differences. The dashboard's weighted percentage divides total signed
variance by total expected KG; individual percentages are not added or averaged.
Opening and correction events are excluded from ordinary movement variance.
Raw ledger pieces, weights and nominal-per-piece values are evidence snapshots;
inventory controls may record an absolute final count or weight. They are not
summed in grouped reports. Use Movement Pieces/Volume for executed stock flow,
Net Company Pieces/Change for signed inventory effects, and Comparable Expected/
Variance for ordinary movement comparisons. Original snapshots remain available
in optional columns and the immutable ledger form.
Internal movement volume is distinct from zero company net change. Correction
ledger measurements can be absolute final totals; use signed correction differences
or Net Company Change for inventory effects. A weight variance is not a financial loss.

Return Discrepancies keeps original event totals and cumulative actual returns at
each posting. A complete-return comparison is applicable only when the complete
event flag is set. A displayed zero for an incomplete return is not proof that
individual original and returned item weights match. Reconciliation Evidence keeps
system and physical statuses/timestamps separate. Inventory Corrections links back
to the full request for actor, reason and independent approval history.

Click an actionable KPI or a recent ledger entry to inspect its authorized source
records. Report navigation grants no additional stock permissions. Read-only
auditors remain read-only. No dashboard approval bypass exists.

Print the standard Delivery Slip after completion. A separate catch-weight section
shows each posted delivery measurement once, with executed pieces, lot/serial,
package and net KG. Standard branding, addresses and ordinary-product rows remain.
Subsequent returns do not rewrite the original delivery. Draft weights are not
presented as delivered. Totals cover tracked net product content, not gross weight.

Choose a report beside Export CSV on the dashboard. CSV is UTF-8 with a BOM and
quoted columns, explicit KG fields and spreadsheet-formula text protection.
Exports use authorized server filters and fixed safe fields. Current-stock exports
ignore historical dates; date/movement filters apply to ledger-based exports.
Use standard report searches for workflow date filtering. CSV exports and current
reporting are bounded at 10,000 rows/identities; narrow filters when necessary.
Grouped rounding is performed for display only; canonical totals are summed before
display conversion. No native XLSX export is advertised by this addon.

## Troubleshooting and limits

- **Missing measurement:** independently weigh the executed detailed operation;
  nominal KG cannot substitute for actual weight.
- **Insufficient actual weight:** verify dispatch measurement, exact source identity
  and stock reconciliation before validating. More reserved pieces do not create KG.
- **Approval invalidated/stale:** stock or proposal changed. Capture a new snapshot,
  remeasure where required and obtain fresh independent approval.
- **Company/filter denied:** select an authorized active company and accessible
  product/location/lot/package. Ask your administrator for the appropriate role.
- **Report unavailable:** failed retrieval is distinct from empty stock; retry after
  resolving the displayed server error. Missing balances need investigation.
- **No active products:** finish measured opening approval/posting; pending
  configurations are not operational inventory.

Supported stock operations are the verified receipt, delivery, internal, tracked
lot/serial, package-aware, partial/backorder, allocated return, scrap and approved
inventory controls described above. Unsupported routes may be blocked to protect
stock integrity. Third-party consignment, cross-company transit, transparent push
routes, return chains, scrap reversal and standalone package repacking/nesting
remain outside scope. No weight reservations, automatic weight-based pricing or
invoicing, weight-based valuation, automated accounting correction, scale/IoT,
manufacturing, POS, prediction or automatic discrepancy repair is included.

## Backup, update and removal

Before an update, back up PostgreSQL and the matching Odoo filestore together.
Test the backup restore and addon update on an isolated copy with the same server
and dependencies. Keep a copy of the previously installed addon source outside
the live addons path. Stop stock entry during the maintenance window; update the
addon with Odoo's normal module update mechanism, restart the server, then compare
standard pieces, catch-weight balances, ledger totals and pending approvals.
Migration compatibility is limited to paths explicitly verified in the release
evidence; a current-version update does not prove an earlier-version migration.

Uninstallation removes custom configuration, measurements, balances, approvals and
ledger history. Back up before removal and retain the original version and its
matching database/filestore. Standard pieces remain standard Odoo records; custom
weights cannot be inferred afterward. Reinstallation starts without historical
weight reconstruction. Any new activation requires independently measured opening
balances and fresh independent approval. Never restore individual balance rows or
edit posted history to repair a discrepancy. Use an independently verified
consistent backup for recovery and contact support for investigation.

## Customer FAQ

**Does it track pieces and actual weight?** Yes. Standard Odoo pieces and independently measured actual weight remain separate.

**Is actual weight a fixed conversion?** No. Nominal KG per piece is a comparison reference; each executed operation needs an actual measurement.

**Can I activate existing stock?** Yes. Prepare each current identity, enter measured opening weight, submit for independent approval and post activation.

**Are lot-specific weights available?** Yes. Exact lot, location and package identities retain separate balances and history.

**Can individual serials have different weights?** Yes. Each serial line has one piece and its own measured weight.

**Are packages supported?** Supported measured package movements preserve net product weight. Standalone repacking and nesting are excluded.

**Can partial deliveries have different weights?** Yes. Measure the executed portion; each subsequent backorder requires a new measurement.

**Can weight be corrected independently?** Yes. An independently approved weight-only correction posts a new signed ledger event.

**Does that correction change valuation?** No. Weight-only corrections leave standard pieces, valuation and accounting unchanged.

**Can managers approve tolerance exceptions?** Yes, where the configuration allows independent approval. Hard stock integrity rules remain mandatory.

**Do I need independent approval users?** Yes. At least a requester and a different active company-authorized Catch-Weight Manager are required.

**Does it reserve stock by weight?** No. Standard reservations remain in pieces.

**Does it calculate invoices by weight?** No. Automatic weight pricing, invoicing and weight-based valuation are excluded.

**Does it connect directly to weighing scales?** No scale hardware or IoT integration is included. Staff enter actual measurements.

**Does it support manufacturing or POS?** No. Manufacturing and POS catch-weight integrations are excluded. Industry examples refer to supported inventory operations only.

**Can multiple companies use it?** Yes. Shared products can have independent company configurations, permissions, stock and weight records.

**Can reports be exported?** Seven fixed-schema CSV exports are Excel-compatible. Delivery slips print as PDF through the server renderer. Native XLSX is excluded.

**How do I request a demo or support?** Email [Golok Technology](mailto:patelyash.gokul@gmail.com) with the subject "Schedule Demo - Catch-Weight Inventory" or "Support - Catch-Weight Inventory". The Apps listing also includes Request Demo and Contact Support links. A configured email application is required.

Support: patelyash.gokul@gmail.com. No support response-time guarantee or live demo credentials are provided.
