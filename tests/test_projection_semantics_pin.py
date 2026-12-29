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

PINNED_SEMANTICS = 8
PINNED = {
    "celerp/__init__.py": "16cb0fa737b72fb5",
    "celerp/accounting_roles.py": "daad27ba370882a2",
    "celerp/agent_markers.py": "08c3a02b472e80f7",
    "celerp/ai/__init__.py": "3543b4693a36a109",
    "celerp/ai/batch.py": "724d656233fd5ffc",
    "celerp/ai/card.py": "048740c277685897",
    "celerp/ai/cleanup.py": "4954ae7fc61f38c3",
    "celerp/ai/conversations.py": "b5fcfceacba07028",
    "celerp/ai/deadlines.py": "ba3d7a2dc77a1ac6",
    "celerp/ai/files.py": "04cfbf9b716e0975",
    "celerp/ai/jobs.py": "3ef27df08ede1e81",
    "celerp/ai/llm.py": "d57bebe42dd61f12",
    "celerp/ai/memory.py": "7dc46667a095bb49",
    "celerp/ai/names.py": "8d5467619214465b",
    "celerp/ai/page_count.py": "4256aefb65f5aac3",
    "celerp/ai/quota.py": "fe03d0931f67960b",
    "celerp/ai/reverse.py": "c82aedea0c5b83dd",
    "celerp/ai/service.py": "de2af0866fd0e8a1",
    "celerp/ai/tools.py": "b7a40f31e132e830",
    "celerp/ai/usage.py": "e2c72bb1a430d0f7",
    "celerp/alembic_config.py": "6865e9f390bb934a",
    "celerp/capacity.py": "b795ad50e1769f7f",
    "celerp/cli.py": "191f8a5c93285f7a",
    "celerp/compat.py": "a64e620c0874f61a",
    "celerp/compliance/__init__.py": "2affe36a7e47d5f8",
    "celerp/compliance/answers.py": "db5a4b0ccaa3ad78",
    "celerp/compliance/checklist.py": "599ed788bec3028a",
    "celerp/compliance/contracts.py": "e4a0e85d9218950d",
    "celerp/compliance/credentials.py": "23fedc8ba11152cb",
    "celerp/compliance/entries.py": "f89ff800e61023cd",
    "celerp/compliance/gate.py": "79d1f105b175167c",
    "celerp/compliance/guard.py": "675a7200128b7b1d",
    "celerp/compliance/obligation.py": "49fe8d52085165ed",
    "celerp/compliance/operations.py": "46ff36f15df896b5",
    "celerp/compliance/records.py": "e7d1d41661ce3959",
    "celerp/compliance/returns.py": "66aad50962e9bd76",
    "celerp/compliance/scheduler.py": "7adc6c0e6fd4dd16",
    "celerp/config.py": "d04a295977874fd6",
    "celerp/config_store.py": "4a148b496f94e234",
    "celerp/connectors/__init__.py": "abfbfe71e25935a7",
    "celerp/connectors/base.py": "fa31e3f226169c60",
    "celerp/connectors/celerp.py": "c44cdb7826418bc3",
    "celerp/connectors/celerp_key.py": "4142f0b7f76bb56d",
    "celerp/connectors/daily_scheduler.py": "b823803fd5aaa3b1",
    "celerp/connectors/execution.py": "db02e5f8a685d2b0",
    "celerp/connectors/first_sync.py": "b793acade9066f7e",
    "celerp/connectors/http.py": "cc50a2811f13e2d7",
    "celerp/connectors/images.py": "6d81dc826b457b29",
    "celerp/connectors/outbound_queue.py": "83624d234ffb4af6",
    "celerp/connectors/ownership.py": "ce7bc6797e22d131",
    "celerp/connectors/product_links.py": "ec933310d529ca5d",
    "celerp/connectors/quickbooks.py": "5dc12d9b8482490c",
    "celerp/connectors/registry.py": "a394746e74d17b47",
    "celerp/connectors/relay_token.py": "6c3637443054a5a5",
    "celerp/connectors/remote_state.py": "ce754208defc0f8c",
    "celerp/connectors/shopify.py": "f4c328030d4a1e32",
    "celerp/connectors/shopify_compliance.py": "aeeb89bf27e98e03",
    "celerp/connectors/stripe.py": "a4fdedbea1ecd640",
    "celerp/connectors/sync_runner.py": "4cbff07752a109c1",
    "celerp/connectors/upsert.py": "4a7baf817b7a0353",
    "celerp/connectors/webhook_reconcile.py": "b04d52a332ea2445",
    "celerp/connectors/webhooks.py": "9857c52358ca3142",
    "celerp/connectors/woocommerce.py": "609b834573f2a69f",
    "celerp/connectors/xero.py": "ba6ffcea3eaf9139",
    "celerp/credentials.py": "00d3627f63dd38e8",
    "celerp/db.py": "305d5232d1f88e1c",
    "celerp/db_catalog.py": "ef99ed10d006e2ff",
    "celerp/db_url.py": "3efff05b5d0de3c0",
    "celerp/downloads.py": "0aa3dfc46f014141",
    "celerp/embedded_pg.py": "abe154f0d3bd53c5",
    "celerp/error_body.py": "a6efa39235c939ee",
    "celerp/events/__init__.py": "3543b4693a36a109",
    "celerp/events/engine.py": "7c0023abc2f1ba6c",
    "celerp/events/schemas.py": "9cb6cbaf896b741d",
    "celerp/events/types.py": "bb489f757569435d",
    "celerp/exchange/__init__.py": "25e30f476d313a66",
    "celerp/exchange/cii.py": "d3cb2853cf875cb2",
    "celerp/exchange/en16931.py": "2ef87259a2c05662",
    "celerp/exchange/ubl.py": "05f6fb89deb330a7",
    "celerp/gateway/__init__.py": "9e15ef437e720c30",
    "celerp/gateway/bootstrap.py": "60516629035ad1ff",
    "celerp/gateway/client.py": "11be685ab2b6da4b",
    "celerp/gateway/state.py": "fbc50e763d40fdbe",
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
    "celerp/importers/adapters/base.py": "014ca712aa95604c",
    "celerp/importers/adapters/exports/__init__.py": "3db194247f3d96b7",
    "celerp/importers/adapters/exports/adapter.py": "39a97e60801ac4a0",
    "celerp/importers/adapters/exports/book.py": "b0fcd43cd764197c",
    "celerp/importers/adapters/exports/bundle.py": "6d23714b6bdb6114",
    "celerp/importers/adapters/exports/files.py": "6f86ae4aad899dcc",
    "celerp/importers/adapters/exports/ledger.py": "c4397442282b977b",
    "celerp/importers/adapters/exports/qbo.py": "67fa77e9349b6c89",
    "celerp/importers/adapters/exports/reconcile.py": "be1afa939bfb4125",
    "celerp/importers/adapters/exports/sage50.py": "555829de473c8459",
    "celerp/importers/adapters/exports/steps.py": "ad63aa7a799946d4",
    "celerp/importers/adapters/exports/xero.py": "361ba2b3fe211794",
    "celerp/importers/adapters/manager_io/__init__.py": "2fae86090270ca51",
    "celerp/importers/adapters/manager_io/adapter.py": "f39b64739130933a",
    "celerp/importers/adapters/manager_io/attachments.py": "64b133a5f64aba51",
    "celerp/importers/adapters/manager_io/book.py": "02572d765a75c0e9",
    "celerp/importers/adapters/manager_io/fields.py": "04b5d5b2cd76a511",
    "celerp/importers/adapters/manager_io/ledger.py": "7a8988b9de314737",
    "celerp/importers/adapters/manager_io/mappings.py": "f3bff19c068b501f",
    "celerp/importers/adapters/manager_io/protobuf.py": "b0b610ad26009a5f",
    "celerp/importers/adapters/manager_io/reconcile.py": "918595caeb23939f",
    "celerp/importers/adapters/manager_io/sqlite_reader.py": "94c91def8b8bcb92",
    "celerp/importers/adapters/manager_io/types.py": "e85fda3af8cd86a7",
    "celerp/importers/adapters/odoo/__init__.py": "2485b07bf1c61d7c",
    "celerp/importers/adapters/odoo/adapter.py": "41b8f100f250a2a8",
    "celerp/importers/adapters/odoo/attachments.py": "a80197fc37df6bb0",
    "celerp/importers/adapters/odoo/book.py": "7e9f9a3a5c13d6d3",
    "celerp/importers/adapters/odoo/dump.py": "bfd7fc7054e68536",
    "celerp/importers/adapters/registry.py": "0efe46dab00396a8",
    "celerp/importers/importer.py": "d1d295168b2f2077",
    "celerp/importers/results.py": "138bdfe2ee30fea7",
    "celerp/importers/sample/__init__.py": "76b91353748b79e2",
    "celerp/importers/schema.py": "7b4679e5b8b87fe4",
    "celerp/importers/sinks.py": "59e3916a0c29de7e",
    "celerp/importers/tabular.py": "41e624b779eb3e8d",
    "celerp/importers/tax_types.py": "d929e4c3d91cb13e",
    "celerp/inventory_codes.py": "0db18535f3f6bf30",
    "celerp/json_text.py": "b30898ea587a99f9",
    "celerp/localization/__init__.py": "e8091a095282c968",
    "celerp/localization/apply.py": "8baa9c2781b8c1b4",
    "celerp/localization/identity.py": "7c79bb65b783e2e5",
    "celerp/localization/language.py": "f7f79368f5a8637c",
    "celerp/localization/notice.py": "f6fb38378c0eed44",
    "celerp/localization/pack_fields.py": "1cf263d8f87537e5",
    "celerp/localization/rate_review.py": "9c231ceff2540ac7",
    "celerp/localization/subdivision.py": "4f259d5372f40b75",
    "celerp/localization/taxcodes.py": "30cab0904791cd05",
    "celerp/localization/upgrade.py": "c4eb06122d2239d6",
    "celerp/main.py": "de6b3dfa2a831e4e",
    "celerp/middleware.py": "90291d9a137b9ff4",
    "celerp/migrations/_auto_stamp.py": "a9b22ed8a1a32a33",
    "celerp/migrations/_data_reconcile.py": "0a8f60f105ffd59b",
    "celerp/migrations/_json_compat.py": "e818456f85ef6c18",
    "celerp/migrations/_locks.py": "555f1a4d7155655d",
    "celerp/migrations/compatibility.py": "9623921ec7524bc3",
    "celerp/models/__init__.py": "c4f97b91fb294a64",
    "celerp/models/accounting.py": "2bda3fe5636dc22e",
    "celerp/models/ai.py": "16b628dd51311d0f",
    "celerp/models/auth.py": "3ae467239e43edd4",
    "celerp/models/base.py": "2f1e13c9cff4a92d",
    "celerp/models/company.py": "a3fb63fdfe28ca5a",
    "celerp/models/company_peer.py": "394a18aac26eaf8c",
    "celerp/models/compliance.py": "6095222fff612007",
    "celerp/models/connector_config.py": "c644fcc947d07e2a",
    "celerp/models/connector_execution.py": "6cf26cc1a999543a",
    "celerp/models/connector_first_sync.py": "9deda10cb06df201",
    "celerp/models/connector_media.py": "dc87b07dacd8bd41",
    "celerp/models/connector_source.py": "367a17eca5b294ef",
    "celerp/models/import_batch.py": "fff4cef0e1fcd439",
    "celerp/models/ledger.py": "3cb06cf9cf25d080",
    "celerp/models/migration.py": "190287958549000a",
    "celerp/models/notification.py": "f7d23f255c1ea9e7",
    "celerp/models/payment_closure.py": "7c572e9520c8bcb3",
    "celerp/models/projections.py": "81e406a7d0480601",
    "celerp/models/share.py": "48b627eac1b8f539",
    "celerp/models/subscription_email.py": "aec50ba733d00a8d",
    "celerp/models/supporter.py": "831c7076f34f31c3",
    "celerp/models/sync_run.py": "3b45d775b5358624",
    "celerp/modules/__init__.py": "1848a9adc77a1a76",
    "celerp/modules/audit.py": "fd4c36d76d18d8d5",
    "celerp/modules/boundary.py": "281a6c0a4058aa2a",
    "celerp/modules/demotion.py": "a3377cff05b6ce57",
    "celerp/modules/importer.py": "caa9a73df1e13e1a",
    "celerp/modules/keyed_slot.py": "d27cd52f978f6b49",
    "celerp/modules/license.py": "2eda101ea3ff26dc",
    "celerp/modules/loader.py": "6f3299bb634253a9",
    "celerp/modules/marketplace_stage.py": "61c2790f71fac8f9",
    "celerp/modules/meta.py": "85ef3f3c067fb002",
    "celerp/modules/migrations_runner.py": "d320171f4ff8541b",
    "celerp/modules/outcome.py": "31ee3d843fe9489a",
    "celerp/modules/pack_admission.py": "a362f48ce87543d2",
    "celerp/modules/registry.py": "66bd5fd53d8389d8",
    "celerp/modules/requirements.py": "e3319ac45f23f27e",
    "celerp/modules/slots.py": "f9491560ecc529c1",
    "celerp/notifications/__init__.py": "3543b4693a36a109",
    "celerp/notifications/service.py": "94f76149ec261faa",
    "celerp/notifications/sse.py": "796d9ff63a19993a",
    "celerp/openapi_parameters.py": "7dbf136a2b773f69",
    "celerp/output/__init__.py": "5c04595997820c90",
    "celerp/output/branding.py": "e7dd6e589d79b877",
    "celerp/output/doc_print.py": "89830453913abf22",
    "celerp/output/document_context.py": "c22fe58371b64cb8",
    "celerp/output/layout.py": "2e25441baac90d2d",
    "celerp/output/pdf.py": "05add91316807284",
    "celerp/output/share_render.py": "5fd55d10247c92a6",
    "celerp/projections/__init__.py": "3543b4693a36a109",
    "celerp/projections/engine.py": "2f8ce3823b17f2af",
    "celerp/projections/handlers/__init__.py": "3543b4693a36a109",
    "celerp/projections/handlers/marketplace.py": "98ff33bfb0ef7424",
    "celerp/projections/handlers/shopify.py": "04bf7a0fc1c1884d",
    "celerp/projections/handlers/system.py": "6394ab9aec1d0cf8",
    "celerp/projections/handlers/tax_return.py": "181571c12827cbb0",
    "celerp/projections/retired.py": "35625c0a72500f26",
    "celerp/routers/__init__.py": "3543b4693a36a109",
    "celerp/routers/attachments.py": "cae98ca300e57493",
    "celerp/routers/auth.py": "d9fbbeba6898546a",
    "celerp/routers/companies.py": "3657d1ca4bfeea49",
    "celerp/routers/company_backup.py": "ab5b8e17eb1b817f",
    "celerp/routers/company_peers.py": "4b182e45e7882f01",
    "celerp/routers/debug.py": "9e22d49f45919f94",
    "celerp/routers/events.py": "67377e6b22700f61",
    "celerp/routers/health.py": "65376e09b442f9a1",
    "celerp/routers/help.py": "91b40587d9d79b8a",
    "celerp/routers/ledger.py": "0a691c970ec9897b",
    "celerp/routers/localization.py": "7658e3684ec536dc",
    "celerp/routers/migrations.py": "7ff2c400fd14bc7b",
    "celerp/routers/notifications.py": "513847dd5c7e5de7",
    "celerp/routers/search.py": "e521e610a7dbfbaf",
    "celerp/routers/stars.py": "7d6883ac89eeaf7e",
    "celerp/routers/system.py": "2fd3abfa00f01f63",
    "celerp/routers/tax_compliance.py": "042ba5339c2934b7",
    "celerp/routers/tax_returns.py": "57185d81ab15b24a",
    "celerp/runtime.py": "b6a4f35e5a8d24f3",
    "celerp/schemas/__init__.py": "3543b4693a36a109",
    "celerp/schemas/numbers.py": "6eae804f096c1ba4",
    "celerp/services/__init__.py": "3543b4693a36a109",
    "celerp/services/account_roles.py": "bf631a7e9d98ba02",
    "celerp/services/activity_redaction.py": "fbbdd84844e38d1c",
    "celerp/services/app_paths.py": "372751eb353f1a80",
    "celerp/services/attachments.py": "77a3c9024e3e55a4",
    "celerp/services/auth.py": "d50c313dbc31f711",
    "celerp/services/auto_je.py": "0621ca87954f4894",
    "celerp/services/background.py": "572e9f771b5ece79",
    "celerp/services/backup.py": "9c80499917e06ea9",
    "celerp/services/backup_export.py": "34c7c8d480aba941",
    "celerp/services/backup_import.py": "994d2b7e20353ba0",
    "celerp/services/backup_repo.py": "55c7afb678f81e58",
    "celerp/services/backup_scheduler.py": "6cf2c7336511c63d",
    "celerp/services/backup_state.py": "df4a2e287a1ec1a5",
    "celerp/services/bootstrap.py": "4d2fb03c895e7d4e",
    "celerp/services/business_time.py": "adcfe29e78762d59",
    "celerp/services/business_type.py": "c638396c38b2fa25",
    "celerp/services/cash_basis.py": "2b17cb32aa313e86",
    "celerp/services/cloud_entitlement.py": "ef7dda0880c29f33",
    "celerp/services/cogs_backfill.py": "94ea0a8720031a25",
    "celerp/services/collection.py": "05453541edd6b632",
    "celerp/services/company_backup.py": "a22b5550bb3090ff",
    "celerp/services/company_backup_files.py": "66c24d8c8dd0216f",
    "celerp/services/company_files.py": "664f34f11e75a651",
    "celerp/services/company_handoff_crypto.py": "25c77c00b3a512ac",
    "celerp/services/company_handoff_links.py": "55f60620ad3caa6f",
    "celerp/services/company_handoff_sender.py": "2cda7eb92c814faa",
    "celerp/services/company_handoff_transfer.py": "ce681fbab9ab75aa",
    "celerp/services/company_lifecycle.py": "b2337d942654a665",
    "celerp/services/company_lock.py": "dd8f3311a7256751",
    "celerp/services/company_reset.py": "08bc3f9ea2321c4c",
    "celerp/services/company_settings.py": "15f964cbef7fe944",
    "celerp/services/connector_media.py": "003f310466a63fd0",
    "celerp/services/cost_visibility.py": "b3ae248a21a143a6",
    "celerp/services/counter_upgrade.py": "85aee47e474d0c5c",
    "celerp/services/csv_export.py": "d649676167eb110c",
    "celerp/services/currencies.py": "65d34194207e027c",
    "celerp/services/demo.py": "3828bd1e5a568875",
    "celerp/services/dev_release_guard.py": "fd66f9033144c880",
    "celerp/services/doc_asset_lines.py": "618b841254b0d281",
    "celerp/services/doc_balance.py": "c553b34e5a3fb83d",
    "celerp/services/doc_posting_dependents.py": "8754a8e32c3b906b",
    "celerp/services/document_lines.py": "ce0ed682bee3abc1",
    "celerp/services/email.py": "f956027aadd3cd54",
    "celerp/services/email_codes.py": "6f764a1061e88de4",
    "celerp/services/expiry.py": "798f20d0cb7fa14b",
    "celerp/services/field_fingerprints.py": "eded21d4580c9b99",
    "celerp/services/field_schema.py": "b5e9873f938de3a5",
    "celerp/services/firm_view.py": "b24296c18b0a69ea",
    "celerp/services/fulfill.py": "eb0a896e92590734",
    "celerp/services/goods_cost.py": "3170fc8144e50ffb",
    "celerp/services/holdings.py": "054e4cdf4a2469f8",
    "celerp/services/import_stage.py": "5100eeb3301a39c3",
    "celerp/services/item_erasure.py": "c784b24a80f488ec",
    "celerp/services/je_keys.py": "9195995c255b0677",
    "celerp/services/journal_accounts.py": "814e922109c6a9aa",
    "celerp/services/journal_reversals.py": "4fd4a2bdd17556dd",
    "celerp/services/landed_cost.py": "3ee71f2126c71922",
    "celerp/services/ledger_display.py": "f766c5b3245ebe01",
    "celerp/services/ledger_rows.py": "14a74f8fe8df82d2",
    "celerp/services/ledger_sources.py": "3eadd4c12f95a3ee",
    "celerp/services/line_measures.py": "f2ca0fd4d5331e2f",
    "celerp/services/line_taxes.py": "484c66b3e68b15c9",
    "celerp/services/list_behavior.py": "316c42e695e9b9be",
    "celerp/services/location_default_notice.py": "b30046add2844c80",
    "celerp/services/locations.py": "32f2396445e97f16",
    "celerp/services/lot_origin.py": "1abd0f364217dd17",
    "celerp/services/migration_batches.py": "37d63e1852f4fb6c",
    "celerp/services/migration_core_sink.py": "45f6921da6c66f47",
    "celerp/services/migration_export_requests.py": "a2a9b4278707ba7e",
    "celerp/services/migration_move_requests.py": "7b50ec7358432176",
    "celerp/services/migration_scan_store.py": "6b8021a3b668111f",
    "celerp/services/migration_templates.py": "40383ba8fc338ec5",
    "celerp/services/migration_xero_attachments.py": "b0b0b3f14110a886",
    "celerp/services/migrations.py": "ddbb7492477e7366",
    "celerp/services/module_journals.py": "2fd4012cfde56231",
    "celerp/services/money.py": "f95796c186fa8a9e",
    "celerp/services/nav_overrides.py": "0a5099c1a312f00c",
    "celerp/services/outbound_url.py": "9bffdfaef211e372",
    "celerp/services/password_reset.py": "fa81ce9498f9aafe",
    "celerp/services/payment_terms.py": "bdb8f9ec739c33a3",
    "celerp/services/payments.py": "685e5193ba255823",
    "celerp/services/peer_access.py": "bdd1c13e49481512",
    "celerp/services/peer_accounts.py": "5628b7946e8f9b80",
    "celerp/services/peer_attachment_sync.py": "e846c3217ed16895",
    "celerp/services/peer_attachments.py": "1e621ff26770bd70",
    "celerp/services/peer_attention.py": "fc669228b8c5c57f",
    "celerp/services/peer_documents.py": "fd702f691d6b6fba",
    "celerp/services/peer_identity.py": "c6306ccb6f75284d",
    "celerp/services/peer_import.py": "ea5ff046d3d89c58",
    "celerp/services/peer_inventory.py": "13e806f089fec4d8",
    "celerp/services/peer_journals.py": "12fa4b86690aeaf9",
    "celerp/services/peer_lines.py": "dc1d7d9c67c0ac06",
    "celerp/services/peer_payments.py": "c759aafe1bc68c38",
    "celerp/services/peer_refunds.py": "0a5237a8a2db6e08",
    "celerp/services/periods.py": "e5cd7b6d901313b1",
    "celerp/services/permissions.py": "396e239f75f437f8",
    "celerp/services/physical_codes.py": "eb0d723ddd4a8a77",
    "celerp/services/pick.py": "228f0c194e55d4da",
    "celerp/services/posting_dates.py": "07493a37da31218e",
    "celerp/services/posting_readiness.py": "803ae3baca8afcc8",
    "celerp/services/pricing.py": "e2ef75038c57f01a",
    "celerp/services/provisioning.py": "fa81300c72abbb5e",
    "celerp/services/recognition.py": "46c56699b7886941",
    "celerp/services/reconciled_marks.py": "b973a791c6e599ea",
    "celerp/services/record_quantities.py": "69d6ff25b659eb86",
    "celerp/services/relay_share.py": "ac5daf2822b82265",
    "celerp/services/reorder.py": "9011be240df819ac",
    "celerp/services/runtime_state.py": "e94842735b63c511",
    "celerp/services/session_tracker.py": "5ce11e45e78610b3",
    "celerp/services/shipping.py": "0300d2376f6c751a",
    "celerp/services/star_cta.py": "cc8cefd08ea2a368",
    "celerp/services/starter_modules.py": "8afb2d6abccb2728",
    "celerp/services/statement_line_upgrade.py": "8f590c9d5c0f2e53",
    "celerp/services/status_doc_backfill.py": "08bfa33763690e93",
    "celerp/services/supporter_badge.py": "ac82c7f5d62101f1",
    "celerp/services/system_health.py": "c2d9c76817b27c40",
    "celerp/services/tax_seed_notice.py": "1356612d0d6ea406",
    "celerp/services/terms.py": "ceb4165e10c224a3",
    "celerp/services/turn_off_preflight.py": "c3f66210f081e6bd",
    "celerp/services/units.py": "f41cc05c993f6a57",
    "celerp/services/update.py": "8c645bbc1187b7ce",
    "celerp/services/vertical_presets.py": "716d7d0f92a1abc8",
    "celerp/services/visible_text.py": "5c517dbb8d207cb7",
    "celerp/services/withholding_correction.py": "e262df1aad8e0abb",
    "celerp/session_gate.py": "330d10955617237a",
    "celerp/tax_regimes.py": "14784900e0a2e18f",
    "default_modules/celerp-accounting/celerp_accounting/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-accounting/celerp_accounting/account_tree.py": "0aa258acb8b3f2c6",
    "default_modules/celerp-accounting/celerp_accounting/bank_statements.py": "e9c7d78a2ab284cb",
    "default_modules/celerp-accounting/celerp_accounting/chart_rules.py": "618ca05bc58134ae",
    "default_modules/celerp-accounting/celerp_accounting/csv_parser.py": "656e200375088894",
    "default_modules/celerp-accounting/celerp_accounting/funds.py": "d6f5f58038ad3361",
    "default_modules/celerp-accounting/celerp_accounting/import_service.py": "607abbb6766109ff",
    "default_modules/celerp-accounting/celerp_accounting/ledger_accounts.py": "9db3ed0feaa58d78",
    "default_modules/celerp-accounting/celerp_accounting/matcher.py": "903f23e5f5dff64d",
    "default_modules/celerp-accounting/celerp_accounting/migration_sink.py": "bc45f26e3f121ae5",
    "default_modules/celerp-accounting/celerp_accounting/models.py": "550f8641b8065441",
    "default_modules/celerp-accounting/celerp_accounting/projections.py": "db0b848e3b69b6ba",
    "default_modules/celerp-accounting/celerp_accounting/routes.py": "b06269eb8dde5bf1",
    "default_modules/celerp-accounting/celerp_accounting/statement_lines.py": "00564ba86ec78df3",
    "default_modules/celerp-accounting/celerp_accounting/statement_reader.py": "78f80c524db31faa",
    "default_modules/celerp-accounting/celerp_accounting/stripe_payouts.py": "e23b3b6b2eb48b99",
    "default_modules/celerp-accounting/celerp_accounting/suggest.py": "65f17203d30658ed",
    "default_modules/celerp-ai/celerp_ai/__init__.py": "8cf91868d4767f96",
    "default_modules/celerp-ai/celerp_ai/routes.py": "195da96a7024018e",
    "default_modules/celerp-ai/celerp_ai/setup.py": "7f4125f37dcefd62",
    "default_modules/celerp-backup/celerp_backup/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-backup/celerp_backup/routes.py": "7b7eca041bb7883f",
    "default_modules/celerp-backup/celerp_backup/setup.py": "36630f1a1f70d68b",
    "default_modules/celerp-connectors/celerp_connectors/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-connectors/celerp_connectors/routes.py": "f6a35166007a7f10",
    "default_modules/celerp-contacts/celerp_contacts/__init__.py": "5c04595997820c90",
    "default_modules/celerp-contacts/celerp_contacts/migration_sink.py": "b16e585945c54bb9",
    "default_modules/celerp-contacts/celerp_contacts/projections.py": "f5eaefb4477a953d",
    "default_modules/celerp-contacts/celerp_contacts/references.py": "86764359cbe02ccb",
    "default_modules/celerp-contacts/celerp_contacts/services.py": "e1d6941944035faf",
    "default_modules/celerp-docs/celerp_docs/__init__.py": "5c04595997820c90",
    "default_modules/celerp-docs/celerp_docs/consignment_buy.py": "fd964bb7c8febc68",
    "default_modules/celerp-docs/celerp_docs/doc_constants.py": "d8c2c0f47dd87716",
    "default_modules/celerp-docs/celerp_docs/doc_email.py": "c966742ba2095989",
    "default_modules/celerp-docs/celerp_docs/doc_money.py": "0059581339db0e53",
    "default_modules/celerp-docs/celerp_docs/doc_projections.py": "c5b7048aa0ab86b4",
    "default_modules/celerp-docs/celerp_docs/doc_service.py": "9a8693135f923505",
    "default_modules/celerp-docs/celerp_docs/historical_lots.py": "bc05258afcad160a",
    "default_modules/celerp-docs/celerp_docs/import_service.py": "17d375c4cd1804d3",
    "default_modules/celerp-docs/celerp_docs/legacy_credit_notes.py": "0091836f4a873045",
    "default_modules/celerp-docs/celerp_docs/line_bodies.py": "f82b91e741be1504",
    "default_modules/celerp-docs/celerp_docs/migration_sink.py": "440831036c50cc38",
    "default_modules/celerp-docs/celerp_docs/periodic.py": "e962e6ff1ab48cbe",
    "default_modules/celerp-docs/celerp_docs/received.py": "b350a9d6322a361a",
    "default_modules/celerp-docs/celerp_docs/record_copy.py": "bec19ba0dc7b0b0c",
    "default_modules/celerp-docs/celerp_docs/routes.py": "aa7f9a9ec6d89e3b",
    "default_modules/celerp-docs/celerp_docs/routes_payments.py": "66354ae6256527fd",
    "default_modules/celerp-docs/celerp_docs/routes_share.py": "ac41947632a5ec4f",
    "default_modules/celerp-docs/celerp_docs/search.py": "0f6a88560891e25b",
    "default_modules/celerp-docs/celerp_docs/sequences.py": "a7cc1ed9f4fcd38e",
    "default_modules/celerp-docs/celerp_docs/statutory.py": "7a588753739520f0",
    "default_modules/celerp-docs/celerp_docs/taxes.py": "c35d4671ecc463ff",
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/projections.py": "9d7b3c65647dcab9",
    "default_modules/celerp-inventory/celerp_inventory/__init__.py": "5c04595997820c90",
    "default_modules/celerp-inventory/celerp_inventory/migration_sink.py": "c362f95c7e57c254",
    "default_modules/celerp-inventory/celerp_inventory/models_import_batch.py": "bcbf7a92a4a33878",
    "default_modules/celerp-inventory/celerp_inventory/projections.py": "2d946e99c4e6c128",
    "default_modules/celerp-inventory/celerp_inventory/routes.py": "5e58f94c24a07354",
    "default_modules/celerp-inventory/celerp_inventory/routes_attachments.py": "73d8245ee18503cf",
    "default_modules/celerp-inventory/celerp_inventory/search.py": "f64fe08d160b98b7",
    "default_modules/celerp-inventory/celerp_inventory/services.py": "9da4ef773c8eda3d",
    "default_modules/celerp-manufacturing/celerp_manufacturing/__init__.py": "3543b4693a36a109",
    "default_modules/celerp-manufacturing/celerp_manufacturing/costing.py": "358baad8ebe62bba",
    "default_modules/celerp-manufacturing/celerp_manufacturing/expansion.py": "c2ebdef7786ed1b1",
    "default_modules/celerp-manufacturing/celerp_manufacturing/projection_handler.py": "7ea32d9c6dfcf387",
    "default_modules/celerp-subscriptions/celerp_subscriptions/__init__.py": "5c04595997820c90",
    "default_modules/celerp-subscriptions/celerp_subscriptions/billing.py": "087b8a7f871f1851",
    "default_modules/celerp-subscriptions/celerp_subscriptions/collect.py": "9da75319d7de53b2",
    "default_modules/celerp-subscriptions/celerp_subscriptions/metrics.py": "f6b31eacc74368e8",
    "default_modules/celerp-subscriptions/celerp_subscriptions/migration.py": "cdecd8565008b080",
    "default_modules/celerp-subscriptions/celerp_subscriptions/periods.py": "24256ccec632c93e",
    "default_modules/celerp-subscriptions/celerp_subscriptions/search.py": "6f07c516f8d1c0ca",
    "default_modules/celerp-subscriptions/celerp_subscriptions/stripe_link.py": "bc2d85e6516c3d19",
    "default_modules/celerp-subscriptions/celerp_subscriptions/takeover.py": "08d1232e7e27ae78",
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
