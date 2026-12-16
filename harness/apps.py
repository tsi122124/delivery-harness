"""Which app the harness builds for which client.

Each client in Sim Hours is a scenario. The harness has two apps so far: the Halden
Trail refund desk (returns policy, approvals) and the contract-check shop's app
(refund what the ticket asks for). A client with no app gets none, and its deliveries
are answered honestly as not handled.
"""

NO_APP = "none"
APP_FOR_SCENARIO = {
    "halden-trail": "refund_desk",
    "factory-contract-check": "ask_refund",
}


def app_for_scenario(scenario_id: str) -> str:
    return APP_FOR_SCENARIO.get(scenario_id, NO_APP)
