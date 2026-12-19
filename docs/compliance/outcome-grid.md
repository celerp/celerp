# Statutory outcome grid

Written by scripts/build_outcome_grid.py from celerp/compliance/outcomes.py; do not edit.

| Operation | Answer | Operation state | Document | Page text | Action (T2) | Test |
|---|---|---|---|---|---|---|
| invoice | accepted | accepted | issued | Accepted by the tax authority | celerp_docs.statutory._apply: authority ids kept, then post_accepted | test_outcome_grid_cell |
| invoice | rejected | rejected | draft | Rejected by the tax authority: Buyer TIN not registered | celerp_docs.statutory._apply: legal facts cleared, number void, message kept | test_outcome_grid_cell |
| invoice | cancelled | sent | draft | Sending to the tax authority | celerp.compliance.scheduler: answer not allowed for the call; stays sent and is queried | test_outcome_grid_cell |
| invoice | refused_cancel | rejected | draft | Rejected by the tax authority: The authority refused the cancellation | celerp_docs.statutory._apply: legal facts cleared, number void, message kept | test_outcome_grid_cell |
| invoice | outcome_unknown | outcome_unknown | draft | No answer from the tax authority yet | celerp_docs.statutory._apply: marked outcome_unknown | test_outcome_grid_cell |
| invoice | tail_refusal | accepted | draft | Accepted by the tax authority; not posted | celerp_docs.statutory._apply: post_accepted refused, posting_refused recorded | test_outcome_grid_cell |
| void | accepted | sent | issued | Cancelling with the tax authority | celerp.compliance.scheduler: answer not allowed for the call; stays sent and is queried | test_outcome_grid_cell |
| void | rejected | rejected | issued | The tax authority refused the cancellation: Buyer TIN not registered | celerp_docs.statutory._apply_void: cancel_refused recorded, document stays issued | test_outcome_grid_cell |
| void | cancelled | cancelled | void | Cancelled by the tax authority | celerp_docs.statutory._apply_void: void_document with the operation | test_outcome_grid_cell |
| void | refused_cancel | rejected | issued | The tax authority refused the cancellation: The authority refused the cancellation | celerp_docs.statutory._apply_void: cancel_refused recorded, document stays issued | test_outcome_grid_cell |
| void | outcome_unknown | outcome_unknown | issued | No answer from the tax authority yet | celerp_docs.statutory._apply_void: marked outcome_unknown | test_outcome_grid_cell |
| void | tail_refusal | cancelled | issued | Cancelled by the tax authority; not voided | celerp_docs.statutory._apply_void: void_document refused, void_refused recorded | test_outcome_grid_cell |
| return | accepted | accepted | filed | Accepted by the tax authority | celerp.compliance.returns._authority: shown accepted | test_outcome_grid_cell |
| return | rejected | rejected | filed | Rejected by the tax authority: Box 27 does not match the records | celerp.compliance.returns._authority: shown rejected with the message | test_outcome_grid_cell |
| return | cancelled | sent | filed | Sending to the tax authority | celerp.compliance.scheduler: answer not allowed for the call; stays sent and is queried | test_outcome_grid_cell |
| return | refused_cancel | rejected | filed | Rejected by the tax authority: Box 27 does not match the records | celerp.compliance.returns._authority: shown rejected with the message | test_outcome_grid_cell |
| return | outcome_unknown | outcome_unknown | filed | No answer from the tax authority yet | celerp.compliance.returns._authority: shown with no answer | test_outcome_grid_cell |
| return | tail_refusal | accepted | filed | Accepted by the tax authority | celerp.compliance.returns._authority: shown accepted (no posting step) | test_outcome_grid_cell |
| delivery | accepted | accepted | issued | Delivered through the tax authority network | celerp_docs.statutory._apply_delivery: delivery state kept | test_outcome_grid_cell |
| delivery | rejected | rejected | issued | Delivery refused by the tax authority: Buyer TIN not registered | celerp_docs.statutory._apply_delivery: delivery state and message kept | test_outcome_grid_cell |
| delivery | cancelled | sent | issued | Sending to the tax authority | celerp.compliance.scheduler: answer not allowed for the call; stays sent and is queried | test_outcome_grid_cell |
| delivery | refused_cancel | rejected | issued | Delivery refused by the tax authority: The authority refused the cancellation | celerp_docs.statutory._apply_delivery: delivery state and message kept | test_outcome_grid_cell |
| delivery | outcome_unknown | outcome_unknown | issued | No answer from the tax authority yet | celerp_docs.statutory._apply_delivery: delivery state kept | test_outcome_grid_cell |
| delivery | tail_refusal | accepted | issued | Delivered through the tax authority network | celerp_docs.statutory._apply_delivery: delivery state kept (no posting step) | test_outcome_grid_cell |
