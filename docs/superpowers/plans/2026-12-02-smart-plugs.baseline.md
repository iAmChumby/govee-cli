# Smart-plugs baseline (origin/main 125e808, Windows 11, Python 3.11.9)

Recorded 2026-12-02 on a detached checkout of 125e808 with the branch's venv (`pip install -e ".[dev,webui]"`).

## pytest

`pytest -v -p no:cacheprovider -o faulthandler_timeout=90`:

    ======================= 5 failed, 694 passed in 16.65s ========================

Failing node ids (all pre-existing, same file):

- tests/test_schedules_api.py::test_list_reports_owner_last_fire_and_zone_wall_clock
- tests/test_schedules_api.py::test_list_unreadable_state_is_reported_not_hidden
- tests/test_schedules_api.py::test_list_owner_disabled_without_runner
- tests/test_schedules_api.py::test_sun_rule_has_no_next_run_until_location_is_set
- tests/test_schedules_api.py::test_schedules_location_block_carries_the_city_name

(The spec's earlier "690 passed, 1 failed, 3 collection errors" came from a stale checkout with untracked H6022 WIP tests; those files do not exist in this worktree.)

An earlier `pytest -q` run in the branch worktree hung for 30 min with ~2 CPU-seconds used and was killed; the rerun above did not reproduce it. Which test hung is UNKNOWN.

The suite leaks `scenes/zz-test-studio-effect-roundtrip.json` into the repo's `scenes/` folder (pre-existing; left untracked).

## Console (webui/app, after `npm ci`)

- `npm run typecheck` → exit 0
- `npm run lint` → exit 0
- `npm test` → Test Files 40 passed (40); Tests 500 passed (500)
