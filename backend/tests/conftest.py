from time import monotonic, sleep

import pytest


@pytest.fixture
def wait_for_migration():
    def wait(api, migration_id, *statuses):
        deadline = monotonic() + 3
        while True:
            result = api.get(f"/api/migrations/{migration_id}")
            assert result.status_code == 200
            state = result.json()
            if state["status"] in statuses:
                return state
            if monotonic() >= deadline:
                pytest.fail(f"Expected {statuses}, last migration state was {state!r}")
            sleep(0.01)

    return wait
