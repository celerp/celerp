# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Statutory tax compliance: what a country module contributes through the
``tax_compliance`` slot and the states a statutory operation passes through."""

# The settings pages a compliance refusal sends the user to.
SETTINGS_PATH = "/settings/tax-compliance"
CREDENTIALS_PATH = SETTINGS_PATH + "/credentials"
APPROVAL_PATH = SETTINGS_PATH + "/approval"
OPERATIONS_PATH = SETTINGS_PATH + "/operations"
# The tax returns list, and one return under it (the API names a return the same way).
RETURNS_PATH = "/reports/tax-returns"
RETURN_ROUTE = "/{rtype}/{period}"
