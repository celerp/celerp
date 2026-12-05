# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A projection handler cannot change what it computes without PROJECTION_SEMANTICS changing.

Restore and upgrade compare the stored records with this build's replay of the ledger, and
rebuild them only when they were written under other projection semantics
(dev_release_guard.PROJECTION_SEMANTICS). A handler that computes different state from the
same events without a bump makes every older company backup and install disagree with its
own ledger. So the source of every file that defines a replay handler (the kernel's
celerp/projections package and the file of each bundled module's projection_handler), and of
every shipped module those files import, directly or through another (money, pricing, lot
origin and the rest compute replayed state too), is pinned here next to the semantics it was
computed under: a change to any of them fails until the pin is updated, and whoever updates
it decides whether the change needs a bump.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path

from celerp.modules.loader import read_manifest
from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

from shipped_sources import CORE_ROOT, MODULE_ROOT, REPO as ROOT, shipped_sources

PINNED_SEMANTICS = 5
PINNED = {
    "celerp/__init__.py": "16cb0fa737b72fb5",
    "celerp/accounting_roles.py": "23dd00921f8c95d3",
    "celerp/agent_markers.py": "ff66491093110975",
    "celerp/ai/__init__.py": "3543b4693a36a109",
    "celerp/ai/batch.py": "a0efde2350fe9017",
    "celerp/ai/card.py": "048740c277685897",
    "celerp/ai/cleanup.py": "4954ae7fc61f38c3",
    "celerp/ai/conversations.py": "c49dd06026b12907",
    "celerp/ai/deadlines.py": "f127c9a6b3448433",
    "celerp/ai/files.py": "c8e5284d9dc02b12",
    "celerp/ai/jobs.py": "eb4b576a20c8e652",
    "celerp/ai/llm.py": "98dbc26741db320d",
    "celerp/ai/memory.py": "7dc46667a095bb49",
    "celerp/ai/names.py": "8d5467619214465b",
    "celerp/ai/page_count.py": "4256aefb65f5aac3",
    "celerp/ai/quota.py": "fe03d0931f67960b",
    "celerp/ai/service.py": "df0f8dc75a162990",
    "celerp/ai/tools.py": "440f24b0f0376baa",
    "celerp/ai/usage.py": "e2c72bb1a430d0f7",
    "celerp/alembic_config.py": "6865e9f390bb934a",
    "celerp/capacity.py": "b795ad50e1769f7f",
    "celerp/cli.py": "a2493e2fcd2f6357",
    "celerp/compat.py": "a64e620c0874f61a",
    "celerp/config.py": "ac2c619a1b22e00d",
    "celerp/config_store.py": "4a148b496f94e234",
    "celerp/connectors/__init__.py": "6f5bbf37c9cc10e6",
    "celerp/connectors/base.py": "8d8c25aff118b691",
    "celerp/connectors/celerp.py": "13550cd1b9e4f3ff",
    "celerp/connectors/celerp_key.py": "4142f0b7f76bb56d",
    "celerp/connectors/daily_scheduler.py": "37e001c01ee621f1",
    "celerp/connectors/execution.py": "c4eb536b77f24c81",
    "celerp/connectors/first_sync.py": "c71ece47fecb1511",
    "celerp/connectors/http.py": "98d8ea5b4c8a0e7b",
    "celerp/connectors/images.py": "dcef45d3b00941d2",
    "celerp/connectors/outbound_queue.py": "582278ca34b2b41c",
    "celerp/connectors/ownership.py": "b7b5c3c1f0bcc490",
    "celerp/connectors/product_links.py": "3499dbe18705f85b",
    "celerp/connectors/quickbooks.py": "be13fa25ee66d52c",
    "celerp/connectors/registry.py": "5a0e1ad0e79effe4",
    "celerp/connectors/relay_token.py": "2ff205460048b6ed",
    "celerp/connectors/remote_state.py": "d8c22b493674e612",
    "celerp/connectors/shopify.py": "078f129d77adc466",
    "celerp/connectors/sync_runner.py": "cfb7450c2d7e5329",
    "celerp/connectors/upsert.py": "edac021788837e87",
    "celerp/connectors/util.py": "9ee7d79dd9743eee",
    "celerp/connectors/webhook_reconcile.py": "b04d52a332ea2445",
    "celerp/connectors/webhooks.py": "9857c52358ca3142",
    "celerp/connectors/woocommerce.py": "035be63c226e0a97",
    "celerp/connectors/xero.py": "fe6ba46fd64a0e04",
    "celerp/credentials.py": "00d3627f63dd38e8",
    "celerp/db.py": "7c8e4ec01a00da83",
    "celerp/db_catalog.py": "ef99ed10d006e2ff",
    "celerp/db_url.py": "5fddabb6a97a48c0",
    "celerp/downloads.py": "0aa3dfc46f014141",
    "celerp/embedded_pg.py": "4b9f881ab12b52cd",
    "celerp/error_body.py": "af8f735d2df0479a",
    "celerp/events/__init__.py": "3543b4693a36a109",
    "celerp/events/engine.py": "0f47f8dab1d09062",
    "celerp/events/schemas.py": "f5762c3d29e08bf2",
    "celerp/gateway/__init__.py": "8d4946b2f29e3f22",
    "celerp/gateway/bootstrap.py": "60516629035ad1ff",
    "celerp/gateway/client.py": "81afee787115f981",
    "celerp/gateway/state.py": "3b9f9521f09102a4",
    "celerp/held_back.py": "9bdbb291944629ab",
    "celerp/help/__init__.py": "3543b4693a36a109",
    "celerp/help/bundle.py": "2115169bf96f0778",
    "celerp/help/registry.py": "37f5a0d080de1e99",
    "celerp/help/render.py": "1aa9ed2804c193c3",
    "celerp/help/schema.py": "53ebed95367caf48",
    "celerp/help/search.py": "b9b7584f86b61c75",
    "celerp/importers/__init__.py": "3543b4693a36a109",
    "celerp/importers/adapters/__init__.py": "5c04595997820c90",
    "celerp/importers/adapters/attachment_files.py": "0d57ee1f858e108c",
    "celerp/importers/adapters/base.py": "1217a08c78cf0308",
    "celerp/importers/adapters/exports/__init__.py": "3db194247f3d96b7",
    "celerp/importers/adapters/exports/adapter.py": "61fb6e15feda5c8d",
    "celerp/importers/adapters/exports/book.py": "2a9f40d5af5a9c8c",
    "celerp/importers/adapters/exports/bundle.py": "a152d4b789332ae6",
    "celerp/importers/adapters/exports/files.py": "c8958659a41d18a0",
    "celerp/importers/adapters/exports/ledger.py": "9620f6211451aa89",
    "celerp/importers/adapters/exports/qbo.py": "4d88ce314213fb97",
    "celerp/importers/adapters/exports/reconcile.py": "39b1e2eeec55c50e",
    "celerp/importers/adapters/exports/sage50.py": "337819194c08818f",
    "celerp/importers/adapters/exports/steps.py": "3c089a3132fdbb60",
    "celerp/importers/adapters/exports/xero.py": "6c3e9e0fd8fdb3d3",
    "celerp/importers/adapters/manager_io/__init__.py": "2fae86090270ca51",
    "celerp/importers/adapters/manager_io/adapter.py": "bfcf723165c82b0b",
    "celerp/importers/adapters/manager_io/attachments.py": "64b133a5f64aba51",
    "celerp/importers/adapters/manager_io/book.py": "5d11fcd92f764378",
    "celerp/importers/adapters/manager_io/fields.py": "04b5d5b2cd76a511",
    "celerp/importers/adapters/manager_io/ledger.py": "edce50f80c6e536e",
    "celerp/importers/adapters/manager_io/mappings.py": "5da67e0ae0ed730a",
    "celerp/importers/adapters/manager_io/protobuf.py": "15f25efa428bb06a",
    "celerp/importers/adapters/manager_io/reconcile.py": "9838ade4567a266a",
    "celerp/importers/adapters/manager_io/sqlite_reader.py": "94c91def8b8bcb92",
    "celerp/importers/adapters/manager_io/types.py": "e85fda3af8cd86a7",
    "celerp/importers/adapters/odoo/__init__.py": "2485b07bf1c61d7c",
    "celerp/importers/adapters/odoo/adapter.py": "e03ce8c252d68dd2",
    "celerp/importers/adapters/odoo/attachments.py": "a80197fc37df6bb0",
    "celerp/importers/adapters/odoo/book.py": "6e225abf8cb37b68",
    "celerp/importers/adapters/odoo/dump.py": "e3ba6092e6bc1325",
    "celerp/importers/adapters/registry.py": "0efe46dab00396a8",
    "celerp/importers/importer.py": "d1d295168b2f2077",
    "celerp/importers/results.py": "f669873886f68c7a",
    "celerp/importers/sample/__init__.py": "76b91353748b79e2",
    "celerp/importers/schema.py": "12198e5ef2222b83",
    "celerp/importers/sinks.py": "91ad19d83a350a9e",
    "celerp/importers/tabular.py": "3e1272b7c30eac2c",
    "celerp/inventory_codes.py": "0db18535f3f6bf30",
    "celerp/json_text.py": "b30898ea587a99f9",
    "celerp/localization/__init__.py": "c7266652bbacc6dc",
    "celerp/localization/notice.py": "dbb2aa37ae077440",
    "celerp/main.py": "ba248fb07ee0dec0",
    "celerp/middleware.py": "fb8b65c506a89489",
    "celerp/migrations/_auto_stamp.py": "a9b22ed8a1a32a33",
    "celerp/migrations/_data_reconcile.py": "0a8f60f105ffd59b",
    "celerp/migrations/compatibility.py": "9623921ec7524bc3",
    "celerp/models/__init__.py": "5bbcbbd9e031a582",
    "celerp/models/accounting.py": "2bda3fe5636dc22e",
    "celerp/models/ai.py": "16b628dd51311d0f",
    "celerp/models/auth.py": "3ae467239e43edd4",
    "celerp/models/base.py": "2f1e13c9cff4a92d",
    "celerp/models/company.py": "91bdd727a117f7ef",
    "celerp/models/company_peer.py": "394a18aac26eaf8c",
    "celerp/models/connector_config.py": "c644fcc947d07e2a",
    "celerp/models/connector_execution.py": "6cf26cc1a999543a",
    "celerp/models/connector_first_sync.py": "848a22814b8a5c7e",
    "celerp/models/connector_media.py": "dc87b07dacd8bd41",
    "celerp/models/connector_source.py": "367a17eca5b294ef",
    "celerp/models/import_batch.py": "fff4cef0e1fcd439",
    "celerp/models/ledger.py": "9562e625f2910b54",
    "celerp/models/migration.py": "190287958549000a",
    "celerp/models/notification.py": "f7d23f255c1ea9e7",
    "celerp/models/payment_closure.py": "4f4ff6173fe67c4a",
    "celerp/models/projections.py": "0800c9578bdb1761",
    "celerp/models/share.py": "48b627eac1b8f539",
    "celerp/models/subscription_email.py": "aec50ba733d00a8d",
    "celerp/models/supporter.py": "831c7076f34f31c3",
    "celerp/models/sync_run.py": "3b45d775b5358624",
    "celerp/modules/__init__.py": "1848a9adc77a1a76",
    "celerp/modules/audit.py": "ee81cbf017df4e67",
    "celerp/modules/boundary.py": "29ddfbbf6cc457df",
    "celerp/modules/demotion.py": "a3377cff05b6ce57",
    "celerp/modules/importer.py": "f60c7b1420fddc8d",
    "celerp/modules/license.py": "d7f6a4fbb6c13b48",
    "celerp/modules/loader.py": "b29a8cde877116b8",
    "celerp/modules/marketplace_stage.py": "c03b220b5a4e3d1d",
    "celerp/modules/meta.py": "85ef3f3c067fb002",
    "celerp/modules/migrations_runner.py": "d320171f4ff8541b",
    "celerp/modules/outcome.py": "31ee3d843fe9489a",
    "celerp/modules/registry.py": "b65d29044ed506c4",
    "celerp/modules/requirements.py": "7efbac013e703795",
    "celerp/modules/slots.py": "218deedb95a493a2",
    "celerp/notifications/__init__.py": "3543b4693a36a109",
    "celerp/notifications/service.py": "4a9302dab89a708a",
    "celerp/notifications/sse.py": "796d9ff63a19993a",
    "celerp/openapi_parameters.py": "7dbf136a2b773f69",
    "celerp/output/__init__.py": "5c04595997820c90",
    "celerp/output/branding.py": "e7dd6e589d79b877",
    "celerp/output/doc_print.py": "a92e2ddb66c8abcb",
    "celerp/output/document_context.py": "de028caf801f0f54",
    "celerp/output/pdf.py": "b83473f918e308f1",
    "celerp/output/share_render.py": "5fd55d10247c92a6",
    "celerp/projections/__init__.py": "3543b4693a36a109",
    "celerp/projections/engine.py": "3f46b4883d8bc07c",
    "celerp/projections/handlers/__init__.py": "3543b4693a36a109",
    "celerp/projections/handlers/marketplace.py": "98ff33bfb0ef7424",
    "celerp/projections/handlers/shopify.py": "04bf7a0fc1c1884d",
    "celerp/projections/handlers/system.py": "3590802aa6175471",
    "celerp/projections/retired.py": "35625c0a72500f26",
    "celerp/routers/__init__.py": "3543b4693a36a109",
    "celerp/routers/attachments.py": "cae98ca300e57493",
    "celerp/routers/auth.py": "81e5988c7afb9041",
    "celerp/routers/companies.py": "1ad48e73e65b9f50",
    "celerp/routers/company_backup.py": "4b6af98e16a23b57",
    "celerp/routers/company_peers.py": "4b182e45e7882f01",
    "celerp/routers/debug.py": "c94aaddddfdb1932",
    "celerp/routers/events.py": "67377e6b22700f61",
    "celerp/routers/health.py": "b11794d21e3174b0",
    "celerp/routers/help.py": "91b40587d9d79b8a",
    "celerp/routers/ledger.py": "0828e0207f1482c5",
    "celerp/routers/migrations.py": "41e6670df73aeea0",
    "celerp/routers/notifications.py": "513847dd5c7e5de7",
    "celerp/routers/search.py": "e521e610a7dbfbaf",
    "celerp/routers/stars.py": "7d6883ac89eeaf7e",
    "celerp/routers/system.py": "2fd3abfa00f01f63",
    "celerp/runtime.py": "b6a4f35e5a8d24f3",
    "celerp/schemas/__init__.py": "3543b4693a36a109",
    "celerp/schemas/numbers.py": "8e47dc9c93311944",
    "celerp/services/__init__.py": "3543b4693a36a109",
    "celerp/services/account_roles.py": "9883c9c515f135cf",
    "celerp/services/activity_redaction.py": "fa668e1835356447",
    "celerp/services/app_paths.py": "372751eb353f1a80",
    "celerp/services/attachments.py": "f7a5ff6ca25f2785",
    "celerp/services/auth.py": "d50c313dbc31f711",
    "celerp/services/auto_je.py": "6e3929f8e6364efa",
    "celerp/services/background.py": "572e9f771b5ece79",
    "celerp/services/backup.py": "9c80499917e06ea9",
    "celerp/services/backup_export.py": "6c1cc89514287a1b",
    "celerp/services/backup_import.py": "d59e8c2624eb1ac2",
    "celerp/services/backup_repo.py": "0bfd8af69b4cddb0",
    "celerp/services/backup_scheduler.py": "9e3c95d68d94c7ad",
    "celerp/services/backup_state.py": "df4a2e287a1ec1a5",
    "celerp/services/bootstrap.py": "4d2fb03c895e7d4e",
    "celerp/services/business_time.py": "adcfe29e78762d59",
    "celerp/services/business_type.py": "c638396c38b2fa25",
    "celerp/services/cloud_entitlement.py": "f7a4486eb1602e34",
    "celerp/services/cogs_backfill.py": "080d204e80a57d74",
    "celerp/services/collection.py": "143dcedd2ad9d7e6",
    "celerp/services/company_backup.py": "a5643b187c98c84a",
    "celerp/services/company_backup_files.py": "e3ac422a86b94947",
    "celerp/services/company_files.py": "664f34f11e75a651",
    "celerp/services/company_handoff_crypto.py": "25c77c00b3a512ac",
    "celerp/services/company_handoff_links.py": "55f60620ad3caa6f",
    "celerp/services/company_handoff_sender.py": "2cda7eb92c814faa",
    "celerp/services/company_handoff_transfer.py": "ce681fbab9ab75aa",
    "celerp/services/company_lifecycle.py": "b2337d942654a665",
    "celerp/services/company_lock.py": "0590c6096d724bed",
    "celerp/services/company_reset.py": "9cbe5585c375b992",
    "celerp/services/company_settings.py": "a59f0c0a5000d393",
    "celerp/services/connector_media.py": "003f310466a63fd0",
    "celerp/services/cost_visibility.py": "b3ae248a21a143a6",
    "celerp/services/csv_export.py": "d649676167eb110c",
    "celerp/services/currencies.py": "93505e728301f5b1",
    "celerp/services/demo.py": "626ea972e36792b8",
    "celerp/services/dev_release_guard.py": "443f58af93ac82ef",
    "celerp/services/doc_asset_lines.py": "618b841254b0d281",
    "celerp/services/doc_balance.py": "6c2ba85f309f3ede",
    "celerp/services/doc_posting_dependents.py": "8754a8e32c3b906b",
    "celerp/services/document_lines.py": "a444f494c352cf69",
    "celerp/services/email.py": "f956027aadd3cd54",
    "celerp/services/email_codes.py": "6f764a1061e88de4",
    "celerp/services/field_fingerprints.py": "2a8a42fbd6e78d2b",
    "celerp/services/field_schema.py": "ee983569d6ef2331",
    "celerp/services/firm_view.py": "b24296c18b0a69ea",
    "celerp/services/fulfill.py": "0ad6a4f58c2c6158",
    "celerp/services/goods_cost.py": "e34b6e95b4157c89",
    "celerp/services/holdings.py": "d50312d55a2bc565",
    "celerp/services/import_stage.py": "1577591122696dea",
    "celerp/services/item_erasure.py": "8428921cbab7917e",
    "celerp/services/je_keys.py": "9195995c255b0677",
    "celerp/services/journal_accounts.py": "d13c84729f84570b",
    "celerp/services/journal_reversals.py": "4fd4a2bdd17556dd",
    "celerp/services/landed_cost.py": "1852cc1ea8962b47",
    "celerp/services/ledger_display.py": "1a00f644bee4a1c7",
    "celerp/services/ledger_rows.py": "9b1945df67ad6265",
    "celerp/services/ledger_sources.py": "f043e91c8a0affdb",
    "celerp/services/line_measures.py": "8aa03a296d4fa59c",
    "celerp/services/list_behavior.py": "d7e7d2917ae610d2",
    "celerp/services/location_default_notice.py": "b30046add2844c80",
    "celerp/services/locations.py": "a592a766a528bbc1",
    "celerp/services/lot_origin.py": "049044f58eb5ab56",
    "celerp/services/migration_batches.py": "37d63e1852f4fb6c",
    "celerp/services/migration_core_sink.py": "e11f251043895e52",
    "celerp/services/migration_export_requests.py": "a2a9b4278707ba7e",
    "celerp/services/migration_move_requests.py": "7b50ec7358432176",
    "celerp/services/migration_scan_store.py": "791e65ef847a9ff3",
    "celerp/services/migration_templates.py": "40383ba8fc338ec5",
    "celerp/services/migration_xero_attachments.py": "3c95380e641560f3",
    "celerp/services/migrations.py": "a13d9cb350e53ef8",
    "celerp/services/module_journals.py": "200d4d76ef392930",
    "celerp/services/money.py": "80a1b43b3135f651",
    "celerp/services/nav_overrides.py": "0a5099c1a312f00c",
    "celerp/services/outbound_url.py": "9bffdfaef211e372",
    "celerp/services/password_reset.py": "fa81ce9498f9aafe",
    "celerp/services/payment_terms.py": "bdb8f9ec739c33a3",
    "celerp/services/payments.py": "afc40796c942873d",
    "celerp/services/peer_access.py": "bdd1c13e49481512",
    "celerp/services/peer_accounts.py": "9b60445eeb3c1104",
    "celerp/services/peer_attachment_sync.py": "e846c3217ed16895",
    "celerp/services/peer_attachments.py": "1e621ff26770bd70",
    "celerp/services/peer_attention.py": "fc669228b8c5c57f",
    "celerp/services/peer_documents.py": "1ab89e882fd1ce1f",
    "celerp/services/peer_identity.py": "05ddeaa43351ad04",
    "celerp/services/peer_import.py": "ea5ff046d3d89c58",
    "celerp/services/peer_inventory.py": "13e806f089fec4d8",
    "celerp/services/peer_journals.py": "ff199c8325c2c3a3",
    "celerp/services/peer_lines.py": "fff7c4c985c9e95d",
    "celerp/services/peer_payments.py": "757f966193b83bcc",
    "celerp/services/peer_refunds.py": "0a5237a8a2db6e08",
    "celerp/services/periods.py": "5ce083c22a723c15",
    "celerp/services/permissions.py": "396e239f75f437f8",
    "celerp/services/physical_codes.py": "eb0d723ddd4a8a77",
    "celerp/services/pick.py": "27aabb9da8c0aaed",
    "celerp/services/posting_dates.py": "07493a37da31218e",
    "celerp/services/posting_readiness.py": "bf119b9b99548b37",
    "celerp/services/pricing.py": "3664e665440d66bb",
    "celerp/services/provisioning.py": "fa81300c72abbb5e",
    "celerp/services/recognition.py": "ddd4c848504b3944",
    "celerp/services/record_quantities.py": "86da9b04ee8410ad",
    "celerp/services/relay_share.py": "ac5daf2822b82265",
    "celerp/services/reorder.py": "ffe75c76c0bc0aff",
    "celerp/services/runtime_state.py": "e94842735b63c511",
    "celerp/services/session_tracker.py": "de3c0496eb1c11a6",
    "celerp/services/shipping.py": "e3c96348cda871d2",
    "celerp/services/star_cta.py": "cc8cefd08ea2a368",
    "celerp/services/starter_modules.py": "8afb2d6abccb2728",
    "celerp/services/statement_line_upgrade.py": "e8378e09bec08089",
    "celerp/services/status_doc_backfill.py": "08bfa33763690e93",
    "celerp/services/supporter_badge.py": "ac82c7f5d62101f1",
    "celerp/services/system_health.py": "fde48eeeadd96ba1",
    "celerp/services/tax_seed_notice.py": "0153e78108f31797",
    "celerp/services/terms.py": "ceb4165e10c224a3",
    "celerp/services/turn_off_preflight.py": "8492602b032a643d",
    "celerp/services/units.py": "8818373542ff7727",
    "celerp/services/update.py": "8a3d09759bb44abb",
    "celerp/services/vertical_presets.py": "72c3c7f35bce1c39",
    "celerp/session_gate.py": "f292e355c5127d18",
    "celerp/tax_regimes.py": "5881a3f3508b3721",
    "default_modules/celerp-accounting/celerp_accounting/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-accounting/celerp_accounting/models.py": "550f8641b8065441",
    "default_modules/celerp-accounting/celerp_accounting/projections.py": "db0b848e3b69b6ba",
    "default_modules/celerp-ai/celerp_ai/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-ai/celerp_ai/routes.py": "b549fb2d0775a076",
    "default_modules/celerp-ai/celerp_ai/setup.py": "7f4125f37dcefd62",
    "default_modules/celerp-backup/celerp_backup/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-backup/celerp_backup/routes.py": "555e8d183ac0c8d1",
    "default_modules/celerp-backup/celerp_backup/setup.py": "36630f1a1f70d68b",
    "default_modules/celerp-connectors/celerp_connectors/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-connectors/celerp_connectors/routes.py": "cd20c89aff397766",
    "default_modules/celerp-contacts/celerp_contacts/__init__.py": "5c04595997820c90",
    "default_modules/celerp-contacts/celerp_contacts/projections.py": "f8b2fc734de9d2ae",
    "default_modules/celerp-contacts/celerp_contacts/references.py": "702d0f84bd042034",
    "default_modules/celerp-contacts/celerp_contacts/services.py": "8445f292a90c9454",
    "default_modules/celerp-docs/celerp_docs/__init__.py": "5c04595997820c90",
    "default_modules/celerp-docs/celerp_docs/consignment_buy.py": "026c2bd628b57a1f",
    "default_modules/celerp-docs/celerp_docs/doc_constants.py": "fc4a4d2eebe073f4",
    "default_modules/celerp-docs/celerp_docs/doc_email.py": "16fdae6e5194bffc",
    "default_modules/celerp-docs/celerp_docs/doc_money.py": "98c4b4f3041c5afb",
    "default_modules/celerp-docs/celerp_docs/doc_projections.py": "c6c65a37b80856aa",
    "default_modules/celerp-docs/celerp_docs/doc_service.py": "ca755ee65b2d9b40",
    "default_modules/celerp-docs/celerp_docs/historical_lots.py": "a552fb968fe58d32",
    "default_modules/celerp-docs/celerp_docs/import_service.py": "e4f53c06f3ed1b24",
    "default_modules/celerp-docs/celerp_docs/legacy_credit_notes.py": "45a5ca6baff22ab7",
    "default_modules/celerp-docs/celerp_docs/line_bodies.py": "41fceb88b364fbd8",
    "default_modules/celerp-docs/celerp_docs/received.py": "d5c87e1f42350cf1",
    "default_modules/celerp-docs/celerp_docs/record_copy.py": "fe42993868f844e0",
    "default_modules/celerp-docs/celerp_docs/routes.py": "f98528f95efcc6b8",
    "default_modules/celerp-docs/celerp_docs/routes_payments.py": "05d84e73ccb5c871",
    "default_modules/celerp-docs/celerp_docs/routes_share.py": "6a815930b332cdc0",
    "default_modules/celerp-docs/celerp_docs/search.py": "c2b046e3d885cae0",
    "default_modules/celerp-docs/celerp_docs/sequences.py": "eca5df4bfb9ecdf8",
    "default_modules/celerp-docs/celerp_docs/taxes.py": "278dc2b60bb3fc8b",
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/projections.py": "9103e835f9a4cc3f",
    "default_modules/celerp-inventory/celerp_inventory/__init__.py": "5c04595997820c90",
    "default_modules/celerp-inventory/celerp_inventory/migration_sink.py": "a32760ef3195237a",
    "default_modules/celerp-inventory/celerp_inventory/models_import_batch.py": "bcbf7a92a4a33878",
    "default_modules/celerp-inventory/celerp_inventory/projections.py": "f367ed23ddafd4c8",
    "default_modules/celerp-inventory/celerp_inventory/routes.py": "fee2693e7b4b7678",
    "default_modules/celerp-inventory/celerp_inventory/routes_attachments.py": "6ed41c8c3d57bbe6",
    "default_modules/celerp-inventory/celerp_inventory/search.py": "7a4c4f7f0c6151d8",
    "default_modules/celerp-inventory/celerp_inventory/services.py": "b897e31af1b635fa",
    "default_modules/celerp-manufacturing/celerp_manufacturing/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-manufacturing/celerp_manufacturing/costing.py": "f2a7303ff53b29c4",
    "default_modules/celerp-manufacturing/celerp_manufacturing/expansion.py": "4680bbe4490b288d",
    "default_modules/celerp-manufacturing/celerp_manufacturing/projection_handler.py": "f6ae6697fb8c3a12",
}


def _handler_files() -> list[Path]:
    """The kernel projection package and the file of every bundled projection handler, all
    read from shipped_sources: a handler file outside it is refused, never left unpinned."""
    shipped = dict(shipped_sources())
    files = {path for rel, path in shipped.items() if rel.startswith(f"{CORE_ROOT}/projections/")}
    packages = {ROOT / MODULE_ROOT / rel.split("/")[1] for rel in shipped if rel.startswith(f"{MODULE_ROOT}/")}
    for pkg in sorted(packages):
        for contrib in (read_manifest(pkg).get("slots") or {}).get("projection_handler") or []:
            module = Path(*contrib["handler"].split(":")[0].split(".")).with_suffix(".py")
            path = pkg / module if (pkg / module).exists() else ROOT / module
            assert path.relative_to(ROOT).as_posix() in shipped, f"{pkg.name}: {path} is not shipped source"
            files.add(path)
    return sorted(files)


def _module_name(rel: str) -> str:
    """The dotted name a shipped file is imported under (a bundled module's package is the
    directory inside its module folder)."""
    parts = rel.removesuffix(".py").split("/")
    parts = parts[2:] if parts[0] == MODULE_ROOT else parts
    return ".".join(parts[:-1] if parts[-1:] == ["__init__"] else parts)


def _imported(path: Path, name: str) -> set[str]:
    """Every module a file imports, at module level or inside a function: each dotted name,
    its parent packages, and ``from package import submodule`` as the submodule."""
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name("." * node.level + (node.module or ""), package) \
                if node.level else node.module
            found |= {base} | {f"{base}.{alias.name}" for alias in node.names}
    return {".".join(m.split(".")[:i + 1]) for m in found for i in range(m.count(".") + 1)}


def _pinned_files() -> list[Path]:
    """The handler files and every shipped module they reach through their imports."""
    by_name = {_module_name(rel): path for rel, path in shipped_sources()}
    seen: set[Path] = set()
    todo = [(p, _module_name(p.relative_to(ROOT).as_posix())) for p in _handler_files()]
    while todo:
        path, name = todo.pop()
        if path not in seen:
            seen.add(path)
            todo += [(by_name[m], m) for m in _imported(path, name) if m in by_name]
    return sorted(seen)


def _fingerprint(path: Path) -> str:
    """The file's code without comments, formatting or docstrings."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]
    return hashlib.sha256(ast.dump(tree).encode()).hexdigest()[:16]


def test_a_projection_handler_change_comes_with_its_semantics():
    current = {str(p.relative_to(ROOT)): _fingerprint(p) for p in _pinned_files()}
    changed = sorted(set(current.items()) ^ set(PINNED.items()))
    assert (PROJECTION_SEMANTICS, current) == (PINNED_SEMANTICS, PINNED), (
        "A projection handler file or a module it imports changed (" + ", ".join(sorted({f for f, _ in changed})) + "). If it computes "
        "different state from the same ledger events, bump PROJECTION_SEMANTICS in "
        "celerp/services/dev_release_guard.py; either way update the pin in tests/test_projection_semantics_pin.py "
        f"(PINNED_SEMANTICS = {PROJECTION_SEMANTICS}, PINNED = {current!r})")


def test_the_pin_reaches_the_helpers_the_handlers_compute_with():
    pinned = {p.relative_to(ROOT).as_posix() for p in _pinned_files()}
    assert {"celerp/services/money.py", "celerp/services/pricing.py", "celerp/services/goods_cost.py",
            "celerp/services/document_lines.py", "default_modules/celerp-docs/celerp_docs/doc_money.py"} <= pinned
    assert any(p.endswith("/lot_origin.py") for p in pinned)


def test_the_closure_sees_lazy_relative_and_submodule_imports(tmp_path):
    source = tmp_path / "handler.py"
    source.write_text("from celerp.services import money\n"
                      "def apply():\n    from .doc_money import list_money\n    import celerp.services.pricing\n")
    assert {"celerp.services.money", "celerp_docs.doc_money", "celerp.services.pricing", "celerp"} \
        <= _imported(source, "celerp_docs.handler")
