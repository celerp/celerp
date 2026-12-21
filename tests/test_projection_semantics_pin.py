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

PINNED_SEMANTICS = 6
PINNED = {
    "celerp/__init__.py": "16cb0fa737b72fb5",
    "celerp/accounting_roles.py": "355b8f8de48e175c",
    "celerp/agent_markers.py": "ff66491093110975",
    "celerp/ai/__init__.py": "3543b4693a36a109",
    "celerp/ai/batch.py": "de19a676d1b24b38",
    "celerp/ai/card.py": "048740c277685897",
    "celerp/ai/cleanup.py": "4954ae7fc61f38c3",
    "celerp/ai/conversations.py": "b5fcfceacba07028",
    "celerp/ai/deadlines.py": "ba3d7a2dc77a1ac6",
    "celerp/ai/files.py": "c8e5284d9dc02b12",
    "celerp/ai/jobs.py": "3ef27df08ede1e81",
    "celerp/ai/llm.py": "d57bebe42dd61f12",
    "celerp/ai/memory.py": "7dc46667a095bb49",
    "celerp/ai/names.py": "8d5467619214465b",
    "celerp/ai/page_count.py": "4256aefb65f5aac3",
    "celerp/ai/quota.py": "fe03d0931f67960b",
    "celerp/ai/reverse.py": "60aa160105bd1d9c",
    "celerp/ai/service.py": "d9d598d13b8c87a7",
    "celerp/ai/tools.py": "440f24b0f0376baa",
    "celerp/ai/usage.py": "e2c72bb1a430d0f7",
    "celerp/alembic_config.py": "6865e9f390bb934a",
    "celerp/capacity.py": "b795ad50e1769f7f",
    "celerp/cli.py": "a2493e2fcd2f6357",
    "celerp/compat.py": "a64e620c0874f61a",
    "celerp/config.py": "ac2c619a1b22e00d",
    "celerp/config_store.py": "4a148b496f94e234",
    "celerp/connectors/__init__.py": "abfbfe71e25935a7",
    "celerp/connectors/base.py": "5c18412e12580cc0",
    "celerp/connectors/celerp.py": "c44cdb7826418bc3",
    "celerp/connectors/celerp_key.py": "4142f0b7f76bb56d",
    "celerp/connectors/daily_scheduler.py": "37e001c01ee621f1",
    "celerp/connectors/execution.py": "2dd44c671951bdaf",
    "celerp/connectors/first_sync.py": "a30c0fcfe7df5731",
    "celerp/connectors/http.py": "98d8ea5b4c8a0e7b",
    "celerp/connectors/images.py": "dcef45d3b00941d2",
    "celerp/connectors/outbound_queue.py": "3ae0e46e29e75fa8",
    "celerp/connectors/ownership.py": "85ead40d98b7188f",
    "celerp/connectors/product_links.py": "3499dbe18705f85b",
    "celerp/connectors/quickbooks.py": "c9554f71b4e01494",
    "celerp/connectors/registry.py": "a394746e74d17b47",
    "celerp/connectors/relay_token.py": "10fbe10d015f0a61",
    "celerp/connectors/remote_state.py": "d8c22b493674e612",
    "celerp/connectors/shopify.py": "c71627aacdfc89f7",
    "celerp/connectors/stripe.py": "419162601bb01471",
    "celerp/connectors/sync_runner.py": "79a7b2ef1eb86e2f",
    "celerp/connectors/upsert.py": "8946a09f9c601eac",
    "celerp/connectors/webhook_reconcile.py": "b04d52a332ea2445",
    "celerp/connectors/webhooks.py": "9857c52358ca3142",
    "celerp/connectors/woocommerce.py": "2facf65f478e44e6",
    "celerp/connectors/xero.py": "9a7272c3552bdb3f",
    "celerp/credentials.py": "00d3627f63dd38e8",
    "celerp/db.py": "7c8e4ec01a00da83",
    "celerp/db_catalog.py": "ef99ed10d006e2ff",
    "celerp/db_url.py": "5fddabb6a97a48c0",
    "celerp/downloads.py": "0aa3dfc46f014141",
    "celerp/embedded_pg.py": "4b9f881ab12b52cd",
    "celerp/error_body.py": "a6efa39235c939ee",
    "celerp/events/__init__.py": "3543b4693a36a109",
    "celerp/events/engine.py": "99978ad985cc52e5",
    "celerp/events/schemas.py": "1f0f087f27c689d7",
    "celerp/events/types.py": "abcf19bb6b05c412",
    "celerp/gateway/__init__.py": "8d4946b2f29e3f22",
    "celerp/gateway/bootstrap.py": "60516629035ad1ff",
    "celerp/gateway/client.py": "83cea7a657cccaa5",
    "celerp/gateway/state.py": "0fa0cb76dfd0b633",
    "celerp/held_back.py": "9bdbb291944629ab",
    "celerp/help/__init__.py": "3543b4693a36a109",
    "celerp/help/bundle.py": "ed2b3ec548016937",
    "celerp/help/registry.py": "37f5a0d080de1e99",
    "celerp/help/render.py": "1aa9ed2804c193c3",
    "celerp/help/schema.py": "d1af22971bae0685",
    "celerp/help/search.py": "b9b7584f86b61c75",
    "celerp/importers/__init__.py": "3543b4693a36a109",
    "celerp/importers/adapters/__init__.py": "5c04595997820c90",
    "celerp/importers/adapters/attachment_files.py": "0d57ee1f858e108c",
    "celerp/importers/adapters/base.py": "5b26359c2a433c5b",
    "celerp/importers/adapters/exports/__init__.py": "3db194247f3d96b7",
    "celerp/importers/adapters/exports/adapter.py": "39a97e60801ac4a0",
    "celerp/importers/adapters/exports/book.py": "2bcdd42f31946fea",
    "celerp/importers/adapters/exports/bundle.py": "bde6246613d938b5",
    "celerp/importers/adapters/exports/files.py": "fe17ff76457236a9",
    "celerp/importers/adapters/exports/ledger.py": "05789b6cf95546d7",
    "celerp/importers/adapters/exports/qbo.py": "67fa77e9349b6c89",
    "celerp/importers/adapters/exports/reconcile.py": "be1afa939bfb4125",
    "celerp/importers/adapters/exports/sage50.py": "e01fca3468cf15e2",
    "celerp/importers/adapters/exports/steps.py": "ad63aa7a799946d4",
    "celerp/importers/adapters/exports/xero.py": "361ba2b3fe211794",
    "celerp/importers/adapters/manager_io/__init__.py": "2fae86090270ca51",
    "celerp/importers/adapters/manager_io/adapter.py": "f39b64739130933a",
    "celerp/importers/adapters/manager_io/attachments.py": "64b133a5f64aba51",
    "celerp/importers/adapters/manager_io/book.py": "5d3b302fd6a9e1dc",
    "celerp/importers/adapters/manager_io/fields.py": "04b5d5b2cd76a511",
    "celerp/importers/adapters/manager_io/ledger.py": "4b52eaf627fb8421",
    "celerp/importers/adapters/manager_io/mappings.py": "a0002ec4d3cda436",
    "celerp/importers/adapters/manager_io/protobuf.py": "b0b610ad26009a5f",
    "celerp/importers/adapters/manager_io/reconcile.py": "918595caeb23939f",
    "celerp/importers/adapters/manager_io/sqlite_reader.py": "94c91def8b8bcb92",
    "celerp/importers/adapters/manager_io/types.py": "e85fda3af8cd86a7",
    "celerp/importers/adapters/odoo/__init__.py": "2485b07bf1c61d7c",
    "celerp/importers/adapters/odoo/adapter.py": "41b8f100f250a2a8",
    "celerp/importers/adapters/odoo/attachments.py": "a80197fc37df6bb0",
    "celerp/importers/adapters/odoo/book.py": "3103e10581862596",
    "celerp/importers/adapters/odoo/dump.py": "bfd7fc7054e68536",
    "celerp/importers/adapters/registry.py": "0efe46dab00396a8",
    "celerp/importers/importer.py": "d1d295168b2f2077",
    "celerp/importers/results.py": "31339321bb5b8a03",
    "celerp/importers/sample/__init__.py": "76b91353748b79e2",
    "celerp/importers/schema.py": "8f75a40244280ae9",
    "celerp/importers/sinks.py": "59e3916a0c29de7e",
    "celerp/importers/tabular.py": "3010ebb88f8eaea0",
    "celerp/inventory_codes.py": "0db18535f3f6bf30",
    "celerp/json_text.py": "b30898ea587a99f9",
    "celerp/localization/__init__.py": "c7266652bbacc6dc",
    "celerp/localization/notice.py": "f6fb38378c0eed44",
    "celerp/main.py": "dc05b08be1e59cb7",
    "celerp/middleware.py": "4a45703502a6f0ed",
    "celerp/migrations/_auto_stamp.py": "a9b22ed8a1a32a33",
    "celerp/migrations/_data_reconcile.py": "0a8f60f105ffd59b",
    "celerp/migrations/compatibility.py": "9623921ec7524bc3",
    "celerp/models/__init__.py": "212d775b4cec3290",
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
    "celerp/models/ledger.py": "0a2a9dcbdcea40cc",
    "celerp/models/migration.py": "190287958549000a",
    "celerp/models/notification.py": "f7d23f255c1ea9e7",
    "celerp/models/payment_closure.py": "7c572e9520c8bcb3",
    "celerp/models/projections.py": "36d2bc0bbc8a48df",
    "celerp/models/share.py": "48b627eac1b8f539",
    "celerp/models/subscription_email.py": "aec50ba733d00a8d",
    "celerp/models/supporter.py": "831c7076f34f31c3",
    "celerp/models/sync_run.py": "3b45d775b5358624",
    "celerp/modules/__init__.py": "1848a9adc77a1a76",
    "celerp/modules/audit.py": "ee81cbf017df4e67",
    "celerp/modules/boundary.py": "281a6c0a4058aa2a",
    "celerp/modules/demotion.py": "a3377cff05b6ce57",
    "celerp/modules/importer.py": "f60c7b1420fddc8d",
    "celerp/modules/license.py": "2eda101ea3ff26dc",
    "celerp/modules/loader.py": "b29a8cde877116b8",
    "celerp/modules/marketplace_stage.py": "c03b220b5a4e3d1d",
    "celerp/modules/meta.py": "85ef3f3c067fb002",
    "celerp/modules/migrations_runner.py": "d320171f4ff8541b",
    "celerp/modules/outcome.py": "31ee3d843fe9489a",
    "celerp/modules/registry.py": "b65d29044ed506c4",
    "celerp/modules/requirements.py": "7efbac013e703795",
    "celerp/modules/slots.py": "5611db674c558208",
    "celerp/notifications/__init__.py": "3543b4693a36a109",
    "celerp/notifications/service.py": "589ed633d378ae69",
    "celerp/notifications/sse.py": "796d9ff63a19993a",
    "celerp/openapi_parameters.py": "7dbf136a2b773f69",
    "celerp/output/__init__.py": "5c04595997820c90",
    "celerp/output/branding.py": "e7dd6e589d79b877",
    "celerp/output/doc_print.py": "7b5f66418cb5b794",
    "celerp/output/document_context.py": "de028caf801f0f54",
    "celerp/output/pdf.py": "6581a9be4d38aeaf",
    "celerp/output/share_render.py": "5fd55d10247c92a6",
    "celerp/projections/__init__.py": "3543b4693a36a109",
    "celerp/projections/engine.py": "cda0cd0c276bfabe",
    "celerp/projections/handlers/__init__.py": "3543b4693a36a109",
    "celerp/projections/handlers/marketplace.py": "98ff33bfb0ef7424",
    "celerp/projections/handlers/shopify.py": "04bf7a0fc1c1884d",
    "celerp/projections/handlers/system.py": "879248f95ef62e1a",
    "celerp/projections/retired.py": "35625c0a72500f26",
    "celerp/routers/__init__.py": "3543b4693a36a109",
    "celerp/routers/attachments.py": "cae98ca300e57493",
    "celerp/routers/auth.py": "81e5988c7afb9041",
    "celerp/routers/companies.py": "487b6e570713b017",
    "celerp/routers/company_backup.py": "bc5ed91553fbf62a",
    "celerp/routers/company_peers.py": "4b182e45e7882f01",
    "celerp/routers/debug.py": "9e22d49f45919f94",
    "celerp/routers/events.py": "67377e6b22700f61",
    "celerp/routers/health.py": "b3476c41e645410d",
    "celerp/routers/help.py": "91b40587d9d79b8a",
    "celerp/routers/ledger.py": "0828e0207f1482c5",
    "celerp/routers/migrations.py": "7ff2c400fd14bc7b",
    "celerp/routers/notifications.py": "513847dd5c7e5de7",
    "celerp/routers/search.py": "e521e610a7dbfbaf",
    "celerp/routers/stars.py": "7d6883ac89eeaf7e",
    "celerp/routers/system.py": "2fd3abfa00f01f63",
    "celerp/runtime.py": "b6a4f35e5a8d24f3",
    "celerp/schemas/__init__.py": "3543b4693a36a109",
    "celerp/schemas/numbers.py": "a8dbfe09af15d179",
    "celerp/services/__init__.py": "3543b4693a36a109",
    "celerp/services/account_roles.py": "0f7677de1986f8eb",
    "celerp/services/activity_redaction.py": "e7a0e59838ef995d",
    "celerp/services/app_paths.py": "372751eb353f1a80",
    "celerp/services/attachments.py": "3d651d2727aa31fc",
    "celerp/services/auth.py": "d50c313dbc31f711",
    "celerp/services/auto_je.py": "0e153f3d319c704a",
    "celerp/services/background.py": "572e9f771b5ece79",
    "celerp/services/backup.py": "9c80499917e06ea9",
    "celerp/services/backup_export.py": "6c1cc89514287a1b",
    "celerp/services/backup_import.py": "5c27643bcd57cc53",
    "celerp/services/backup_repo.py": "0bfd8af69b4cddb0",
    "celerp/services/backup_scheduler.py": "9e3c95d68d94c7ad",
    "celerp/services/backup_state.py": "df4a2e287a1ec1a5",
    "celerp/services/bootstrap.py": "4d2fb03c895e7d4e",
    "celerp/services/business_time.py": "adcfe29e78762d59",
    "celerp/services/business_type.py": "c638396c38b2fa25",
    "celerp/services/cloud_entitlement.py": "f7a4486eb1602e34",
    "celerp/services/cogs_backfill.py": "96e3f26908118095",
    "celerp/services/collection.py": "4266cd7a1debef7b",
    "celerp/services/company_backup.py": "94c920df3ece2cb2",
    "celerp/services/company_backup_files.py": "e3ac422a86b94947",
    "celerp/services/company_files.py": "664f34f11e75a651",
    "celerp/services/company_handoff_crypto.py": "25c77c00b3a512ac",
    "celerp/services/company_handoff_links.py": "55f60620ad3caa6f",
    "celerp/services/company_handoff_sender.py": "2cda7eb92c814faa",
    "celerp/services/company_handoff_transfer.py": "ce681fbab9ab75aa",
    "celerp/services/company_lifecycle.py": "b2337d942654a665",
    "celerp/services/company_lock.py": "7950e6840f08cac6",
    "celerp/services/company_logo.py": "f343bcd815144df7",
    "celerp/services/company_reset.py": "38254402921a4ebc",
    "celerp/services/company_settings.py": "326237bba2053124",
    "celerp/services/connector_media.py": "003f310466a63fd0",
    "celerp/services/cost_visibility.py": "b3ae248a21a143a6",
    "celerp/services/csv_export.py": "d649676167eb110c",
    "celerp/services/currencies.py": "65d34194207e027c",
    "celerp/services/demo.py": "3828bd1e5a568875",
    "celerp/services/dev_release_guard.py": "ea9f5eeacf7f45b0",
    "celerp/services/doc_asset_lines.py": "618b841254b0d281",
    "celerp/services/doc_balance.py": "6c2ba85f309f3ede",
    "celerp/services/doc_posting_dependents.py": "8754a8e32c3b906b",
    "celerp/services/document_lines.py": "ce0ed682bee3abc1",
    "celerp/services/email.py": "f956027aadd3cd54",
    "celerp/services/email_codes.py": "6f764a1061e88de4",
    "celerp/services/field_fingerprints.py": "68d3e1651c36d59e",
    "celerp/services/field_schema.py": "85920d46f7a53c06",
    "celerp/services/firm_view.py": "b24296c18b0a69ea",
    "celerp/services/fulfill.py": "87ed06761368c1a9",
    "celerp/services/goods_cost.py": "3170fc8144e50ffb",
    "celerp/services/holdings.py": "054e4cdf4a2469f8",
    "celerp/services/import_stage.py": "1577591122696dea",
    "celerp/services/item_erasure.py": "8428921cbab7917e",
    "celerp/services/je_keys.py": "9195995c255b0677",
    "celerp/services/journal_accounts.py": "ee882c13bdf4fc9d",
    "celerp/services/journal_reversals.py": "4fd4a2bdd17556dd",
    "celerp/services/landed_cost.py": "3ee71f2126c71922",
    "celerp/services/ledger_display.py": "cc815dc9f7b15412",
    "celerp/services/ledger_rows.py": "ceb30ff176001f9d",
    "celerp/services/ledger_sources.py": "3eadd4c12f95a3ee",
    "celerp/services/line_measures.py": "e4e72401379d11ff",
    "celerp/services/list_behavior.py": "d7e7d2917ae610d2",
    "celerp/services/location_default_notice.py": "b30046add2844c80",
    "celerp/services/locations.py": "a592a766a528bbc1",
    "celerp/services/lot_origin.py": "0293712bc2443d52",
    "celerp/services/migration_batches.py": "37d63e1852f4fb6c",
    "celerp/services/migration_core_sink.py": "e11f251043895e52",
    "celerp/services/migration_export_requests.py": "a2a9b4278707ba7e",
    "celerp/services/migration_move_requests.py": "7b50ec7358432176",
    "celerp/services/migration_scan_store.py": "6b8021a3b668111f",
    "celerp/services/migration_templates.py": "40383ba8fc338ec5",
    "celerp/services/migration_xero_attachments.py": "b0b0b3f14110a886",
    "celerp/services/migrations.py": "ddbb7492477e7366",
    "celerp/services/module_journals.py": "2fd4012cfde56231",
    "celerp/services/money.py": "4a5692bf1fba4fe0",
    "celerp/services/nav_overrides.py": "57bbde1dae53aba9",
    "celerp/services/outbound_url.py": "9bffdfaef211e372",
    "celerp/services/password_reset.py": "fa81ce9498f9aafe",
    "celerp/services/payment_terms.py": "bdb8f9ec739c33a3",
    "celerp/services/payments.py": "67b0eabf14060290",
    "celerp/services/peer_access.py": "bdd1c13e49481512",
    "celerp/services/peer_accounts.py": "5628b7946e8f9b80",
    "celerp/services/peer_attachment_sync.py": "e846c3217ed16895",
    "celerp/services/peer_attachments.py": "1e621ff26770bd70",
    "celerp/services/peer_attention.py": "fc669228b8c5c57f",
    "celerp/services/peer_documents.py": "1ab89e882fd1ce1f",
    "celerp/services/peer_identity.py": "c6306ccb6f75284d",
    "celerp/services/peer_import.py": "ea5ff046d3d89c58",
    "celerp/services/peer_inventory.py": "13e806f089fec4d8",
    "celerp/services/peer_journals.py": "7c0eddab26e8e117",
    "celerp/services/peer_lines.py": "62d4d5cea8c60a68",
    "celerp/services/peer_payments.py": "c759aafe1bc68c38",
    "celerp/services/peer_refunds.py": "0a5237a8a2db6e08",
    "celerp/services/periods.py": "5ce083c22a723c15",
    "celerp/services/permissions.py": "396e239f75f437f8",
    "celerp/services/physical_codes.py": "eb0d723ddd4a8a77",
    "celerp/services/pick.py": "27aabb9da8c0aaed",
    "celerp/services/posting_dates.py": "07493a37da31218e",
    "celerp/services/posting_readiness.py": "bdf775d24ddd30d9",
    "celerp/services/pricing.py": "e93b742bf927c407",
    "celerp/services/provisioning.py": "fa81300c72abbb5e",
    "celerp/services/recognition.py": "46c56699b7886941",
    "celerp/services/reconciled_marks.py": "bb572ef1bc00001f",
    "celerp/services/record_quantities.py": "9f30d2e9916b5854",
    "celerp/services/relay_share.py": "ac5daf2822b82265",
    "celerp/services/reorder.py": "887ddbe0c48b683b",
    "celerp/services/runtime_state.py": "e94842735b63c511",
    "celerp/services/session_tracker.py": "de3c0496eb1c11a6",
    "celerp/services/shipping.py": "2b9d6e7a695ae133",
    "celerp/services/star_cta.py": "cc8cefd08ea2a368",
    "celerp/services/starter_modules.py": "8afb2d6abccb2728",
    "celerp/services/statement_line_upgrade.py": "8f590c9d5c0f2e53",
    "celerp/services/status_doc_backfill.py": "08bfa33763690e93",
    "celerp/services/supporter_badge.py": "ac82c7f5d62101f1",
    "celerp/services/system_health.py": "fde48eeeadd96ba1",
    "celerp/services/tax_seed_notice.py": "0153e78108f31797",
    "celerp/services/terms.py": "ceb4165e10c224a3",
    "celerp/services/turn_off_preflight.py": "8492602b032a643d",
    "celerp/services/units.py": "f41cc05c993f6a57",
    "celerp/services/update.py": "8a3d09759bb44abb",
    "celerp/services/vertical_presets.py": "72c3c7f35bce1c39",
    "celerp/services/visible_text.py": "5c517dbb8d207cb7",
    "celerp/session_gate.py": "330d10955617237a",
    "celerp/tax_regimes.py": "5881a3f3508b3721",
    "default_modules/celerp-accounting/celerp_accounting/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-accounting/celerp_accounting/account_tree.py": "0aa258acb8b3f2c6",
    "default_modules/celerp-accounting/celerp_accounting/bank_statements.py": "0d774925f8ba0864",
    "default_modules/celerp-accounting/celerp_accounting/chart_rules.py": "618ca05bc58134ae",
    "default_modules/celerp-accounting/celerp_accounting/csv_parser.py": "a892eafe3f356493",
    "default_modules/celerp-accounting/celerp_accounting/funds.py": "f996db475d6bf06f",
    "default_modules/celerp-accounting/celerp_accounting/import_service.py": "607abbb6766109ff",
    "default_modules/celerp-accounting/celerp_accounting/ledger_accounts.py": "9db3ed0feaa58d78",
    "default_modules/celerp-accounting/celerp_accounting/matcher.py": "903f23e5f5dff64d",
    "default_modules/celerp-accounting/celerp_accounting/migration_sink.py": "bc45f26e3f121ae5",
    "default_modules/celerp-accounting/celerp_accounting/models.py": "550f8641b8065441",
    "default_modules/celerp-accounting/celerp_accounting/projections.py": "db0b848e3b69b6ba",
    "default_modules/celerp-accounting/celerp_accounting/routes.py": "0b21ea7cb0695cab",
    "default_modules/celerp-accounting/celerp_accounting/statement_lines.py": "00564ba86ec78df3",
    "default_modules/celerp-accounting/celerp_accounting/statement_reader.py": "4b8efefb731bfb8b",
    "default_modules/celerp-accounting/celerp_accounting/stripe_payouts.py": "b69c61387db4c5d1",
    "default_modules/celerp-accounting/celerp_accounting/suggest.py": "65f17203d30658ed",
    "default_modules/celerp-ai/celerp_ai/__init__.py": "8cf91868d4767f96",
    "default_modules/celerp-ai/celerp_ai/routes.py": "a8d1f83ee50248bf",
    "default_modules/celerp-ai/celerp_ai/setup.py": "7f4125f37dcefd62",
    "default_modules/celerp-backup/celerp_backup/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-backup/celerp_backup/routes.py": "0b3d98a450fa5aa3",
    "default_modules/celerp-backup/celerp_backup/setup.py": "36630f1a1f70d68b",
    "default_modules/celerp-connectors/celerp_connectors/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-connectors/celerp_connectors/routes.py": "19ac97ab23cadc93",
    "default_modules/celerp-contacts/celerp_contacts/__init__.py": "5c04595997820c90",
    "default_modules/celerp-contacts/celerp_contacts/migration_sink.py": "b16e585945c54bb9",
    "default_modules/celerp-contacts/celerp_contacts/projections.py": "de5703964737405d",
    "default_modules/celerp-contacts/celerp_contacts/references.py": "4b49cdd595708a44",
    "default_modules/celerp-contacts/celerp_contacts/services.py": "9e820e7452c5bfa3",
    "default_modules/celerp-docs/celerp_docs/__init__.py": "5c04595997820c90",
    "default_modules/celerp-docs/celerp_docs/consignment_buy.py": "d08cac01d546595a",
    "default_modules/celerp-docs/celerp_docs/doc_constants.py": "c9bd5c1d35f1620f",
    "default_modules/celerp-docs/celerp_docs/doc_email.py": "9b205c56006fb3e8",
    "default_modules/celerp-docs/celerp_docs/doc_money.py": "3594a173e26a0bd3",
    "default_modules/celerp-docs/celerp_docs/doc_projections.py": "333d514523b4043f",
    "default_modules/celerp-docs/celerp_docs/doc_service.py": "bfeb6d840dfafa39",
    "default_modules/celerp-docs/celerp_docs/historical_lots.py": "a552fb968fe58d32",
    "default_modules/celerp-docs/celerp_docs/import_service.py": "7880c9011d77fda1",
    "default_modules/celerp-docs/celerp_docs/legacy_credit_notes.py": "8657cf882c3b2d32",
    "default_modules/celerp-docs/celerp_docs/line_bodies.py": "41fceb88b364fbd8",
    "default_modules/celerp-docs/celerp_docs/migration_sink.py": "3f2f799d4f6994a5",
    "default_modules/celerp-docs/celerp_docs/periodic.py": "e962e6ff1ab48cbe",
    "default_modules/celerp-docs/celerp_docs/received.py": "35bfe3fa61639e58",
    "default_modules/celerp-docs/celerp_docs/record_copy.py": "04045aa5ccec57be",
    "default_modules/celerp-docs/celerp_docs/related.py": "114fa18b8ed1d6d9",
    "default_modules/celerp-docs/celerp_docs/routes.py": "ca38eb037a281b79",
    "default_modules/celerp-docs/celerp_docs/routes_payments.py": "66354ae6256527fd",
    "default_modules/celerp-docs/celerp_docs/routes_share.py": "e77c14ec324c0e90",
    "default_modules/celerp-docs/celerp_docs/search.py": "0f6a88560891e25b",
    "default_modules/celerp-docs/celerp_docs/sequences.py": "eca5df4bfb9ecdf8",
    "default_modules/celerp-docs/celerp_docs/taxes.py": "10f0bb84b280554e",
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/projections.py": "9d7b3c65647dcab9",
    "default_modules/celerp-inventory/celerp_inventory/__init__.py": "5c04595997820c90",
    "default_modules/celerp-inventory/celerp_inventory/migration_sink.py": "c362f95c7e57c254",
    "default_modules/celerp-inventory/celerp_inventory/models_import_batch.py": "bcbf7a92a4a33878",
    "default_modules/celerp-inventory/celerp_inventory/projections.py": "74263fb639dd7010",
    "default_modules/celerp-inventory/celerp_inventory/routes.py": "0e1a009265476b97",
    "default_modules/celerp-inventory/celerp_inventory/routes_attachments.py": "73d8245ee18503cf",
    "default_modules/celerp-inventory/celerp_inventory/search.py": "7a4c4f7f0c6151d8",
    "default_modules/celerp-inventory/celerp_inventory/services.py": "a705fccd1518b546",
    "default_modules/celerp-manufacturing/celerp_manufacturing/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-manufacturing/celerp_manufacturing/costing.py": "358baad8ebe62bba",
    "default_modules/celerp-manufacturing/celerp_manufacturing/expansion.py": "9fc534472833d035",
    "default_modules/celerp-manufacturing/celerp_manufacturing/projection_handler.py": "e7ffeb10c661f573",
    "default_modules/celerp-subscriptions/celerp_subscriptions/__init__.py": "5c04595997820c90",
    "default_modules/celerp-subscriptions/celerp_subscriptions/billing.py": "34163dbdd7a3711b",
    "default_modules/celerp-subscriptions/celerp_subscriptions/collect.py": "24ac524b5287aa1e",
    "default_modules/celerp-subscriptions/celerp_subscriptions/metrics.py": "486a3712fbfaf7fa",
    "default_modules/celerp-subscriptions/celerp_subscriptions/migration.py": "cdecd8565008b080",
    "default_modules/celerp-subscriptions/celerp_subscriptions/periods.py": "07fae25f5b7e972e",
    "default_modules/celerp-subscriptions/celerp_subscriptions/search.py": "6f07c516f8d1c0ca",
    "default_modules/celerp-subscriptions/celerp_subscriptions/stripe_link.py": "71e3877f9509e7fc",
    "default_modules/celerp-subscriptions/celerp_subscriptions/takeover.py": "e204224c70553570",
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
