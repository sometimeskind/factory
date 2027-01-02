"""factory/factory.toml and the stages' stage.toml parse, and a typo in either is an error,
not a default."""

import copy
import json
import re
import tomllib
from datetime import time, timedelta

import pytest
from helpers_factory import homelab_tree_only

from factory.orchestrator import config


def raw():
    with config.DEFAULT_PATH.open("rb") as handle:
        return tomllib.load(handle)


def raw_stages():
    return config.read_stages(config.DEFAULT_PATH.parent / "stages")


def parse(data=None, stages=None):
    return config.parse(raw() if data is None else data, raw_stages() if stages is None else stages)


def test_the_committed_definition_loads():
    cfg = config.load()
    assert [repo.name for repo in cfg.repos if repo.issues] == ["sometimeskind/homelab"]
    assert len(cfg.repos) == 12
    assert cfg.trusted_authors == {"sometimeskind", "app/sometimeskind-pilot", "app/sometimeskind-handoff"}
    assert cfg.quiet_period.total_seconds() == 600


def test_the_committed_definition_has_the_pr_sides_keys():
    cfg = config.load()
    # The bots left ignored_authors at #3001's cut-over: their PRs go through the factory.
    assert cfg.ignored_authors == frozenset() and cfg.operator == "sometimeskind"
    assert cfg.issue_repo == "sometimeskind/homelab"
    assert cfg.item_lookback.days == 30 and cfg.deploy_check_delay.total_seconds() == 600
    assert (cfg.continuation_limit, cfg.orphan_limit) == (3, 2)


def test_the_committed_definition_says_what_each_repos_merge_deploys():
    homelab, *others = config.load().repos
    assert "kubernetes/" in homelab.deploy_paths and "talos/" in homelab.deploy_paths and homelab.deploys_through is None
    # The factory's own repo (homelab#3254): the tick picks the program up from trunk itself, and
    # what silhouette runs deploys (homelab#4375).
    factory = next(repo for repo in others if repo.name == "sometimeskind/factory")
    assert factory.deploys_through is None and factory.deploy_paths == ("deploy/silhouette/", "infra/silhouette/")
    satellites = [repo for repo in others if repo is not factory]
    assert all(repo.deploys_through == homelab.name and repo.deploy_paths == () for repo in satellites)


def test_the_committed_definition_names_homelab_s_hand_applied_modules():
    # The modules only the operator applies and whose result nothing at home shows (#3312);
    # talos/ and helm/ are not among them: the cluster shows what they change.
    homelab, *satellites = config.load().repos
    assert dict(homelab.hand_applied) == {
        "backblaze/": "backblaze", "desec/": "desec", "cloudflare/": "cloudflare",
        "tailscale/": "tailscale", "hetzner/": "hetzner", "uptimerobot/": "uptimerobot",
    }
    assert all(repo.hand_applied == () for repo in satellites)


@pytest.mark.parametrize(
    ("hand_applied", "says"),
    [
        ({"hetzner/": "hetzner-edge"}, "module"),
        ({"terraform/": "hetzner"}, "deploy_paths"),
        (["hetzner/"], "table"),
    ],
)
def test_a_wrong_hand_applied_table_is_refused(hand_applied, says):
    data = copy.deepcopy(raw())
    data["github"]["repos"][0]["hand_applied"] = hand_applied
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_the_committed_definition_has_all_that_talos_reads_wait_on_the_talos_apply():
    # Only the operator applies talos/, helm/ and the three directories under kubernetes/ that
    # talos/ reads into inline manifests (homelab#4537), and the cluster shows what they change:
    # their deploy check waits on the apply and still looks (#3857).
    homelab, *others = config.load().repos
    assert dict(homelab.cluster_applied) == {
        "helm/": "talos",
        "kubernetes/agent-rbac/": "talos",
        "kubernetes/argocd-bootstrap/": "talos",
        "kubernetes/gateway-rbac/": "talos",
        "talos/": "talos",
    }
    # So does infra/silhouette/ in the factory's own repo, shown by silhouette (homelab#4375).
    assert {repo.name: dict(repo.cluster_applied) for repo in others if repo.cluster_applied} == {
        "sometimeskind/factory": {"infra/silhouette/": "silhouette"},
    }


@pytest.mark.parametrize(
    ("cluster_applied", "says"),
    [
        ({"talos/": "talos-cluster"}, "module"),
        ({"terraform/": "talos"}, "deploy_paths"),
        (["talos/"], "table"),
        ({"hetzner/": "talos"}, "hand_applied"),
        ({"talos/": "hetzner"}, "hand_applied"),
    ],
)
def test_a_wrong_cluster_applied_table_is_refused(cluster_applied, says):
    data = copy.deepcopy(raw())
    data["github"]["repos"][0]["cluster_applied"] = cluster_applied
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_the_committed_definition_names_homelab_s_session_paths():
    # The dependency-upgrades skill's types B to E: talos/ and helm/ (an infra window) and
    # every hand-applied module (the workstation, or a window).
    homelab, *satellites = config.load().repos
    assert {"talos/", "helm/"} <= set(homelab.session_paths)
    assert {prefix for prefix, _ in homelab.hand_applied} <= set(homelab.session_paths)
    assert "kubernetes/" not in homelab.session_paths
    assert all(repo.session_paths == () for repo in satellites)


@pytest.mark.parametrize(
    ("session_paths", "says"),
    [
        (["terraform/"], "deploy_paths"),
        ("talos/", "list"),
        ([""], "list"),
    ],
)
def test_wrong_session_paths_are_refused(session_paths, says):
    data = copy.deepcopy(raw())
    data["github"]["repos"][0]["session_paths"] = session_paths
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_the_committed_definition_names_what_pilot_installs():
    # homelab#4818: ucore/ is live only once the operator runs the bootstrap again. A new file
    # there counts until it is listed as never installed.
    homelab, *others = config.load().repos
    assert homelab.installs("ucore/factory/factory-run.sh") and homelab.installs("ucore/a-new-file.sh")
    for path in ("ucore/README.md", "ucore/tests/test_made_up.py", "ucore/Brewfile", "scripts/ucore/made-up.sh"):
        assert not homelab.installs(path)
    assert not any(repo.installs("ucore/factory/factory-run.sh") for repo in others)


@pytest.mark.parametrize(
    ("paths", "says"),
    [
        ({"installed_paths": "ucore/"}, "installed_paths must be a list"),
        ({"installed_paths": [""]}, "installed_paths must be a list"),
        ({"not_installed": [1]}, "not_installed must be a list"),
        ({"installed_paths": ["kubernetes/apps/"], "not_installed": []}, "overlaps its deploy_paths"),
        ({"installed_paths": ["k"], "not_installed": []}, "overlaps its deploy_paths"),
        ({"not_installed": ["scripts/"]}, "under none of its installed_paths"),
    ],
)
def test_wrong_installed_paths_are_refused(paths, says):
    data = copy.deepcopy(raw())
    data["github"]["repos"][0].update(paths)
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_the_committed_definition_sweeps_for_orphans():
    # On since the board lets the reconciler read the operator's items (factory-board#14).
    assert config.load().orphan_sweep is True


def test_deploying_through_a_repo_that_is_not_listed_is_refused():
    data = copy.deepcopy(raw())
    data["github"]["repos"][1]["deploys_through"] = "sometimeskind/made-up"
    with pytest.raises(config.ConfigError, match="not listed"):
        parse(data)


def test_a_repo_with_deploy_paths_that_also_deploys_through_another_is_refused():
    data = copy.deepcopy(raw())
    data["github"]["repos"][1]["deploy_paths"] = ["kubernetes/"]
    with pytest.raises(config.ConfigError, match="both"):
        parse(data)


def test_the_committed_definition_writes():
    # Build step 3's dry run: stage items and pr-approve items are written for real.
    assert config.load().mode == "write"


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["reconciler"].update(mode="live"),
        lambda d: d["reconciler"].update(quiet_minutes=5),
        lambda d: d["reconciler"].pop("full_read_minutes"),
        lambda d: d["reconciler"].update(quiet_period_minutes=True),
        lambda d: d.update(dispatcher={}),
        lambda d: d["github"]["repos"][0].update(issue=True),
        lambda d: d["github"]["repos"].append({"name": "sometimeskind/homelab"}),
        lambda d: [repo.pop("issues", None) for repo in d["github"]["repos"]],
        lambda d: d["board"].pop("url"),
        lambda d: d["github"].pop("operator"),
        lambda d: d["github"].update(ignored_authors="app/renovate"),
        lambda d: d["reconciler"].update(orphan_sweep=0),
        lambda d: d["reconciler"].update(continuation_limit=True),
        lambda d: d["reconciler"].pop("item_lookback_days"),
        lambda d: d["github"]["repos"][0].update(deploy_path=["kubernetes/"]),
    ],
)
def test_a_wrong_definition_is_refused(change):
    data = copy.deepcopy(raw())
    change(data)
    with pytest.raises(config.ConfigError):
        parse(data)


def test_the_days_hours_are_read_from_the_committed_definition():
    # homelab#3975: the health item from 05:30 UTC, the digest item from 07:00 at the latest.
    cfg = config.load()
    assert (cfg.health_at, cfg.digest_at) == (time(5, 30), time(7, 0))
    data = copy.deepcopy(raw())
    data["reconciler"].update(health_at_utc="00:00", digest_at_utc="23:59")
    cfg = parse(data)
    assert (cfg.health_at, cfg.digest_at) == (time(0, 0), time(23, 59))


@pytest.mark.parametrize("key", ["health_at_utc", "digest_at_utc"])
@pytest.mark.parametrize(
    "value", ["", "6", "6:30", "06:3", "24:00", "06:60", "06:30:00", "06:30Z", "06:30+02:00", " 06:30", "06:30\n", "0630", "half past six", 6, 6.5, True, time(6, 30)]
)
def test_a_malformed_hour_is_refused(key, value):
    data = copy.deepcopy(raw())
    data["reconciler"][key] = value
    with pytest.raises(config.ConfigError, match=key):
        parse(data)


@pytest.mark.parametrize("key", ["health_at_utc", "digest_at_utc"])
def test_a_missing_hour_is_refused(key):
    data = copy.deepcopy(raw())
    data["reconciler"].pop(key)
    with pytest.raises(config.ConfigError, match=f"needs {key}"):
        parse(data)


@pytest.mark.parametrize("digest_at", ["05:30", "05:29"])
def test_a_digest_hour_that_is_not_after_the_healths_is_refused(digest_at):
    data = copy.deepcopy(raw())
    data["reconciler"].update(health_at_utc="05:30", digest_at_utc=digest_at)
    with pytest.raises(config.ConfigError, match="after health_at_utc"):
        parse(data)


def test_the_committed_definition_runs_three_stages_with_the_designs_values():
    # Phase B switches the stages on one at a time, least dangerous first.
    cfg = config.load()
    assert cfg.dispatcher_mode == "run" and cfg.dispatcher_token.startswith("op://")
    assert cfg.switched_on == frozenset({"deploy-check", "review", "assess", "work", "plan", "incident", "approver", "postmortem", "health"})
    assert dict(cfg.pilot_seats) == {"normal": 1, "urgent": 1, "approver": 1}
    assert (cfg.memory_floor_mb, cfg.starts_per_hour) == (1536, 12)
    # Deploy checks have a start limit of their own (#3414).
    assert cfg.deploy_check_starts_per_hour == 12
    assert cfg.usage_backoff.total_seconds() == 3600
    # The combined ceiling, and the factory's own share whatever the sessions use (#3753).
    assert (cfg.five_hour_share, cfg.seven_day_share, cfg.usage_reading.total_seconds()) == (0.85, 0.85, 600)
    assert cfg.urgent_five_hour_share == 0.85
    assert (cfg.own_five_hour_share, cfg.own_seven_day_share) == (0.5, 0.75)


def test_the_committed_stages_have_the_designs_caps_and_a_normal_and_an_urgent_seat_each():
    stages = config.load().stages
    assert {name: stage.cap_minutes for name, stage in stages.items()} == {
        "assess": 40, "work": 180, "review": 40, "deploy-check": 30, "plan": 60, "incident": 40,
        "approver": 10, "health": 30, "postmortem": 40,
    }
    # A plan is never urgent (homelab#4078): one normal seat, and no urgent one. An approver sits
    # in a seat of its own type (homelab#4574). The day's health item is never urgent (homelab#4674),
    # and neither is a postmortem (homelab#4726).
    alone = {"plan": ["normal"], "approver": ["approver"], "health": ["normal"], "postmortem": ["normal"]}
    for name, stage in stages.items():
        assert sorted(seat.type for seat in stage.seats) == alone.get(name, ["normal", "urgent"])
    names = [seat.name for stage in stages.values() for seat in stage.seats]
    assert len(names) == len(set(names)) == 14


def test_the_committed_health_stage_is_switched_on_in_dry_run():
    """homelab#4674: the stage reads the cluster and Grafana, has no tool gateway and no Edit
    tool, and its token only reads. homelab#4782 switches it on with the dry run on."""
    cfg = config.load()
    health = cfg.stages["health"]
    assert "health" in cfg.switched_on and "health" in config.STAGE_NAMES
    assert raw()["health"] == {"dry_run": True} and cfg.health_dry_run is True
    assert (health.kubectl, health.grafana, health.gateway, health.harness) == (True, True, False, "claude")
    assert health.tools == ("Bash", "Read", "Write")
    assert dict(health.token.permissions) == {"contents": "read", "pull_requests": "read", "actions": "read"}


def test_a_definition_that_does_not_say_is_a_dry_run():
    data = copy.deepcopy(raw())
    data["health"] = {"dry_run": False}
    assert parse(data).health_dry_run is False
    data["health"] = {}
    assert parse(data).health_dry_run is True
    del data["health"]
    assert parse(data).health_dry_run is True


@pytest.mark.parametrize("section", [{"dry_run": "yes"}, {"dry_run": 1}, {"dryrun": True}])
def test_a_dry_run_setting_of_another_shape_is_refused(section):
    data = copy.deepcopy(raw())
    data["health"] = section
    with pytest.raises(config.ConfigError, match="health"):
        parse(data)


def test_the_committed_plan_stage_is_defined_and_switched_on():
    """homelab#4078: the plan stage runs a plan item, and homelab#4039's chunk 4 (homelab#4132)
    switches it on. It reads the cluster and not Grafana, and it has no fallback model: the
    role's own (Opus) is the one it runs on."""
    cfg = config.load()
    plan = cfg.stages["plan"]
    assert "plan" in cfg.switched_on
    assert (plan.kubectl, plan.grafana, plan.fallback_model, plan.harness) == (True, False, None, "claude")
    assert "plan" in config.STAGE_NAMES


def test_the_committed_approver_stage_reaches_the_tool_gateway_alone():
    """homelab#4574: no GitHub token (so no clone), no cluster, no Grafana."""
    cfg = config.load()
    approver = cfg.stages["approver"]
    assert "approver" in cfg.switched_on
    assert (approver.token, approver.kubectl, approver.grafana, approver.gateway) == (None, False, False, True)


def test_the_committed_stages_tokens_are_the_designs():
    # "The stages at a glance": no stage writes statuses, and only assess,
    # plan, incident, health and postmortem reach every repo. The approver has none.
    stages = {name: stage for name, stage in config.load().stages.items() if name != "approver"}
    # review reaches homelab, the issue repo, to read a done-when fact there (homelab#3952,
    # the operator's answer to decision sp8frvzx). deploy-check reads the repos whose merges a
    # digest PR carries too (homelab#4787).
    assert {name: stage.token.repos for name, stage in stages.items()} == {
        "assess": "all", "work": "item", "review": "item-and-homelab", "deploy-check": "item-homelab-and-carried", "plan": "all",
        "incident": "all", "health": "all", "postmortem": "all",
    }
    # homelab#4306: only work reads its issue's repo with a second, read-only token.
    assert {name: stage.token.reads for name, stage in stages.items()} == {
        "assess": None, "work": "issue-repo", "review": None, "deploy-check": None, "plan": None,
        "incident": None, "health": None, "postmortem": None,
    }
    # checks and statuses read: the role's gh pr view reads statusCheckRollup (homelab#4379).
    assert dict(stages["assess"].token.permissions) == {
        "issues": "write", "contents": "read", "pull_requests": "read", "actions": "read",
        "checks": "read", "statuses": "read",
    }
    # homelab#4078: every clone read, and its own issue's Order list written; no code write.
    assert dict(stages["plan"].token.permissions) == {
        "issues": "write", "contents": "read", "pull_requests": "read", "actions": "read",
    }
    # homelab#4070: a page's issue filed, and no code write: a fix goes through `work`.
    assert dict(stages["incident"].token.permissions) == dict(stages["assess"].token.permissions)
    # checks and statuses read: gh pr checks (statusCheckRollup) and gh run watch need them (#3307).
    assert dict(stages["work"].token.permissions) == {
        "contents": "write", "pull_requests": "write", "actions": "read", "checks": "read", "statuses": "read",
    }
    # issues read: a done-when item that is a fact on GitHub is read, not taken on trust (homelab#3952).
    assert dict(stages["review"].token.permissions) == {"pull_requests": "write", "contents": "read", "actions": "read", "issues": "read"}
    assert set(stages["deploy-check"].token.permissions.values()) == {"read"}
    # homelab#4109: only work may push a workflow, and only in a repo listed for it.
    assert {name for name, stage in stages.items() if stage.token.workflows is not None} == {"work"}
    assert stages["work"].token.workflows == "listed-repos"
    cfg = config.load()
    listed = {repo.name for repo in cfg.repos if repo.workflows}
    assert listed == {
        f"sometimeskind/{name}"
        for name in ("homelab", "document-pipeline", "transaction-pipeline", "meals-mcp", "factory-board", "factory-gateway", "factory")
    }
    # homelab#4872: a branch's workflow can push an image, so a listed repo's digests need an attestation.
    assert not {image.name for image in cfg.chain.images if image.repo in listed} & cfg.chain.unattested
    for stage in stages.values():
        assert "workflows" not in stage.token.permissions and stage.token.permissions.get("statuses") != "write"


def test_the_run_mode_is_accepted_now_that_the_runner_exists():
    data = copy.deepcopy(raw())
    data["dispatcher"]["mode"] = "run"
    assert parse(data).dispatcher_mode == "run"
    # --dispatcher takes its choices from DISPATCHER_MODES.
    assert config.RUN_MODE in config.DISPATCHER_MODES


def test_the_stages_that_read_the_cluster_say_so():
    cfg = config.load()
    assert {name for name, stage in cfg.stages.items() if stage.kubectl} == {"assess", "work", "deploy-check", "plan", "incident", "health", "postmortem"}
    stages = raw_stages()
    stages["review"]["kubectl"] = "yes"
    with pytest.raises(config.ConfigError, match="kubectl must be a bool"):
        parse(stages=stages)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["dispatcher"].update(mode="live"),
        lambda d: d["dispatcher"].update(ordinary_slots=1),
        lambda d: d["dispatcher"].update(cap_minutes={"assess": 40}),
        lambda d: d["dispatcher"].pop("starts_per_hour"),
        lambda d: d["dispatcher"].pop("deploy_check_starts_per_hour"),
        lambda d: d["dispatcher"].update(deploy_check_starts_per_hour="12"),
        lambda d: d["dispatcher"].pop("five_hour_share"),
        lambda d: d["dispatcher"].update(five_hour_share=50),
        lambda d: d["dispatcher"].update(five_hour_share=0.0),
        lambda d: d["dispatcher"].update(seven_day_share=1.5),
        lambda d: d["dispatcher"].update(urgent_five_hour_share=1.5),
        lambda d: d["dispatcher"].update(urgent_five_hour_share=0.0),
        lambda d: d["dispatcher"].update(urgent_five_hour_share="high"),
        # Below the ordinary share it would hold an urgent item back longer than any other.
        lambda d: d["dispatcher"].update(urgent_five_hour_share=0.4),
        lambda d: d["dispatcher"].update(usage_reading_minutes=0),
        lambda d: d["dispatcher"].update(own_five_hour_share=0.0),
        lambda d: d["dispatcher"].update(own_five_hour_share=50),
        lambda d: d["dispatcher"].update(own_seven_day_share=1.5),
        lambda d: d["dispatcher"].update(own_seven_day_share="half"),
        lambda d: d["dispatcher"].pop("switched_on"),
        lambda d: d["dispatcher"].update(switched_on="assess"),
        lambda d: d["dispatcher"].update(switched_on=["retro"]),
        lambda d: d["dispatcher"].update(switched_on=["assess", "assess"]),
        lambda d: d["dispatcher"].update(memory_floor_mb="1.5G"),
        lambda d: d["dispatcher"]["pilot_seats"].update(normal=-1),
        lambda d: d["dispatcher"]["pilot_seats"].update(normal=True),
        lambda d: d["dispatcher"]["pilot_seats"].pop("urgent"),
        lambda d: d["dispatcher"]["pilot_seats"].pop("approver"),
        lambda d: d["dispatcher"]["pilot_seats"].update(spare=1),
        lambda d: d["board"].pop("dispatcher_token"),
        lambda d: d.pop("dispatcher"),
    ],
)
def test_a_wrong_dispatcher_section_is_refused(change):
    data = copy.deepcopy(raw())
    change(data)
    with pytest.raises(config.ConfigError):
        parse(data)


def test_an_urgent_ceiling_is_optional():
    data = copy.deepcopy(raw())
    data["dispatcher"].pop("urgent_five_hour_share", None)
    assert parse(data).urgent_five_hour_share is None


def test_the_own_shares_are_optional():
    data = copy.deepcopy(raw())
    data["dispatcher"].pop("own_five_hour_share", None)
    data["dispatcher"].pop("own_seven_day_share", None)
    cfg = parse(data)
    assert (cfg.own_five_hour_share, cfg.own_seven_day_share) == (None, None)


def test_the_committed_definition_starts_no_run_in_an_agy_pool():
    # homelab#4814: routing ships switched off. Turning it on is a change of its own.
    cfg = config.load()
    assert all(cfg.pools_of(stage) == ("claude",) for stage in cfg.stages)
    assert cfg.pools == {"agy-claude": config.Pool(0.85, 0.85), "agy-gemini": config.Pool(0.85, 0.85, "gemini-4-neon-high")}


def pooled(**stage_pools):
    data = raw()
    data["dispatcher"]["stage_pools"] = stage_pools
    return data


def test_review_may_list_an_agy_pool_before_claude():
    cfg = parse(pooled(review=["agy-gemini", "claude"]))
    assert cfg.pools_of("review") == ("agy-gemini", "claude") and cfg.pools_of("work") == ("claude",)
    data = raw()
    del data["dispatcher"]["stage_pools"], data["dispatcher"]["pools"]
    assert parse(data).pools_of("review") == ("claude",) and parse(data).pools == {}


@pytest.mark.parametrize("stage", sorted(set(raw_stages()) - {"review"}))
def test_no_other_stage_may_list_an_agy_pool(stage):
    assert parse(pooled(**{stage: ["claude"]})).pools_of(stage) == ("claude",)
    with pytest.raises(config.ConfigError, match="only the review stage"):
        parse(pooled(**{stage: ["agy-gemini", "claude"]}))


@pytest.mark.parametrize(
    ("listed", "says"),
    [
        ([], "must end with claude"),
        (["agy-gemini"], "must end with claude"),
        (["claude", "agy-gemini"], "must end with claude"),
        (["agy-gemini", "agy-gemini", "claude"], "twice"),
        (["gemini", "claude"], "a list of pools"),
        ("claude", "a list of pools"),
        # Its model ID in agy is not checked yet.
        (["agy-claude", "claude"], "a model"),
    ],
)
def test_wrong_pools_of_a_stage_are_refused(listed, says):
    with pytest.raises(config.ConfigError, match=says):
        parse(pooled(review=listed))


def test_pools_of_a_stage_that_is_not_defined_are_refused():
    with pytest.raises(config.ConfigError, match="stage.toml"):
        parse(pooled(retro=["claude"]))


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda pools: pools["agy-gemini"].pop("five_hour_share"), "five_hour_share"),
        (lambda pools: pools["agy-gemini"].update(seven_day_share=0.0), "above 0"),
        (lambda pools: pools["agy-claude"].update(five_hour_share=1.5), "above 0"),
        (lambda pools: pools["agy-gemini"].update(model="claude-opus-5-5"), "not a model ID"),
        (lambda pools: pools["agy-claude"].update(model="claude-opus-5-5"), "takes no model yet"),
        (lambda pools: pools["agy-gemini"].update(shares=1), "shares"),
        (lambda pools: pools.update(claude={"five_hour_share": 0.5, "seven_day_share": 0.5}), "not a pool"),
        (lambda pools: pools.update({"agy-gemini": 0.5}), "must be a table"),
    ],
)
def test_wrong_shares_of_a_pool_are_refused(change, says):
    data = raw()
    change(data["dispatcher"]["pools"])
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_the_committed_definition_runs_both_continuation_arms_side_by_side():
    # homelab#3693: `split` until each arm has its runs for the comparison.
    assert config.load().continuation == "split"


@pytest.mark.parametrize("continuation", ["resume", "handoff", "split"])
def test_each_continuation_is_accepted(continuation):
    data = copy.deepcopy(raw())
    data["runner"] = {"continuation": continuation}
    assert parse(data).continuation == continuation


def test_without_the_runner_section_a_ticket_resumes():
    data = copy.deepcopy(raw())
    data.pop("runner", None)
    assert parse(data).continuation == "resume"
    data["runner"] = {}
    assert parse(data).continuation == "resume"


@pytest.mark.parametrize(
    "runner",
    [{"continuation": "fresh"}, {"continuation": "Split"}, {"continuation": True}, {"continuation": "split", "arms": 2}],
    ids=["unknown-arm", "capitalised", "not-a-string", "unknown-key"],
)
def test_a_wrong_runner_section_is_refused(runner):
    data = copy.deepcopy(raw())
    data["runner"] = runner
    with pytest.raises(config.ConfigError, match=r"\[runner\]"):
        parse(data)


def test_switching_on_a_stage_that_is_defined_is_accepted():
    data = copy.deepcopy(raw())
    data["dispatcher"]["switched_on"] = ["deploy-check"]
    assert parse(data).switched_on == {"deploy-check"}


def test_run_mode_takes_several_switched_on_stages():
    # Each run has a Claude Code state directory of its own, so the one-stage guard is gone.
    data = copy.deepcopy(raw())
    data["dispatcher"].update(mode="run", switched_on=["deploy-check", "assess"])
    assert parse(data).switched_on == {"deploy-check", "assess"}


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda s: s["work"].update(cap_minutes=0), "cap_minutes"),
        (lambda s: s["work"].update(cap_minutes=1441), "cap_minutes"),
        (lambda s: s["work"].update(cap_minutes="180"), "cap_minutes"),
        (lambda s: s["work"].pop("cap_minutes"), "cap_minutes"),
        (lambda s: s["work"].update(model="opus"), "unknown"),
        (lambda s: s["work"].update(seats=[]), "no seat"),
        (lambda s: s["work"]["seats"][0].update(name="Oslo"), "seat's name"),
        (lambda s: s["work"]["seats"][0].update(name="new--york"), "seat's name"),
        (lambda s: s["work"]["seats"][0].update(name="review/1"), "seat's name"),
        (lambda s: s["work"]["seats"][0].update(name="a" * 41), "seat's name"),
        (lambda s: s["work"]["seats"][0].update(type="spare"), "normal or urgent"),
        # The approver's seat type is its stage's alone, and that stage has no other (homelab#4574).
        (lambda s: s["work"]["seats"][0].update(type="approver"), "is normal or urgent, not 'approver'"),
        (lambda s: s["approver"]["seats"][0].update(type="urgent"), "is approver, not 'urgent'"),
        (lambda s: s["work"]["seats"][0].update(runs_on="pilot"), "unknown"),
        (lambda s: s["work"]["seats"][0].update(name="lisbon"), "unique"),
        (lambda s: s.update(deploy_check=s.pop("deploy-check")), "not a stage"),
        (lambda s: s["work"]["token"].update(repos="homelab"), "repos"),
        (lambda s: s["work"]["token"].update(permissions={}), "no permission"),
        (lambda s: s["work"]["token"]["permissions"].update(pull_request="write"), "GitHub knows"),
        (lambda s: s["work"]["token"]["permissions"].update(organization_administration="read"), "GitHub knows"),
        (lambda s: s["work"]["token"]["permissions"].update(workflows="read"), "workflows"),
        (lambda s: s["work"]["token"]["permissions"].update(workflows="write"), "granted per repo"),
        (lambda s: s["work"]["token"].update(repos="item", workflows="all"), "workflows must be one of"),
        (lambda s: s["work"]["token"].update(repos="item", workflows=True), "workflows must be a str"),
        (lambda s: s["work"]["token"].update(repos="item-and-homelab", workflows="listed-repos"), "workflows needs repos"),
        (lambda s: s["work"]["token"].update(repos="all", workflows="listed-repos"), "workflows needs repos"),
        # The carried repos are board data: a token that reaches them only reads (homelab#4787).
        (lambda s: s["deploy-check"]["token"]["permissions"].update(contents="write"), "needs every permission to be read"),
        (lambda s: s["work"]["token"]["permissions"].update(contents="admin"), "contents"),
        (lambda s: s["work"]["token"]["permissions"].update(contents="none"), "contents"),
        (lambda s: s["work"]["token"].pop("permissions"), "permissions"),
        (lambda s: s["work"]["token"].update(scope="item"), "unknown"),
        (lambda s: s["work"]["token"].update(reads="all"), "reads must be one of"),
        (lambda s: s["work"]["token"].update(reads=True), "reads must be a str"),
        (lambda s: s["work"].update(harness="agy"), "harness is one of claude, claude-bg"),
        (lambda s: s["work"].update(harness="bg"), "harness is one of"),
        (lambda s: s["work"].update(harness=True), "harness must be a str"),
        (lambda s: s["review"].update(tools="Bash"), "tools must be a list"),
        (lambda s: s["review"].update(tools=[]), "tools names no tool"),
        (lambda s: s["review"].update(tools=["Bash", "default"]), "is not a built-in tool's name"),
        (lambda s: s["review"].update(tools=["Bash(git *)"]), "is not a built-in tool's name"),
        (lambda s: s["review"].update(tools=[True]), "is not a built-in tool's name"),
        (lambda s: s["review"].update(static_system_prompt="yes"), "static_system_prompt must be a bool"),
        (lambda s: s["work"].update(harness="claude-bg", tools=["Bash"]), "only the claude harness"),
        (lambda s: s["work"].update(harness="claude-bg", static_system_prompt=True), "only the claude harness"),
    ],
)
def test_a_wrong_stage_definition_is_refused(change, says):
    stages = copy.deepcopy(raw_stages())
    change(stages)
    with pytest.raises(config.ConfigError, match=says):
        parse(stages=stages)


@pytest.mark.parametrize("value", ["yes", 1, "listed-repos"])
def test_a_repo_s_workflows_flag_is_a_bool(value):
    data = copy.deepcopy(raw())
    data["github"]["repos"][0]["workflows"] = value
    with pytest.raises(config.ConfigError, match="workflows must be a bool"):
        parse(data)


def test_a_repo_is_not_listed_for_workflows_unless_it_says_so():
    data = copy.deepcopy(raw())
    for entry in data["github"]["repos"]:
        entry.pop("workflows", None)
    assert not any(repo.workflows for repo in parse(data).repos)
    data["github"]["repos"][0]["workflows"] = True
    assert parse(data).repos[0].workflows is True


def test_a_stage_names_its_harness_and_one_without_runs_claude_p():
    stages = copy.deepcopy(raw_stages())
    stages["work"]["harness"] = "claude-bg"
    stages["review"].pop("harness", None)
    cfg = parse(stages=stages)
    assert (cfg.stages["work"].harness, cfg.stages["review"].harness) == ("claude-bg", "claude")


def test_a_stage_may_have_the_tool_gateway():
    stages = copy.deepcopy(raw_stages())
    stages["review"].pop("gateway", None)
    stages["work"]["gateway"] = True
    cfg = parse(stages=stages)
    assert (cfg.stages["work"].gateway, cfg.stages["review"].gateway) == (True, False)
    stages["work"]["gateway"] = "yes"
    with pytest.raises(config.ConfigError, match="gateway"):
        parse(stages=stages)


def test_only_the_committed_deploy_check_runs_lean():
    # homelab#3890, step 1: a trial on deploy-check alone; the other stages follow only if it holds.
    # The approver's `tools` are no trial: they keep its runs from reading a file (homelab#4574).
    # Nor are health's: they leave out Edit (homelab#4674).
    stages = config.load().stages
    assert {name for name, stage in stages.items() if stage.static_system_prompt} == {"deploy-check"}
    assert {name for name, stage in stages.items() if stage.tools} == {"deploy-check", "approver", "health"}
    lean = stages["deploy-check"]
    assert lean.tools == ("Bash", "Read", "Write", "Edit") and lean.static_system_prompt
    # Every built-in tool the role allows is one the run has.
    settings = json.loads((config.DEFAULT_PATH.parent / "roles" / "deploy-check" / "settings.json").read_text())
    allowed = {rule.split("(")[0] for rule in settings["permissions"]["allow"] if not rule.startswith("mcp__")}
    assert allowed <= set(lean.tools)


def test_only_the_committed_work_stage_runs_in_the_background():
    # #3242: the trial is the work stage's alone; the other stages follow only if it holds.
    cfg = config.load()
    assert {name: stage.harness for name, stage in cfg.stages.items()} == {
        name: "claude-bg" if name == "work" else "claude" for name in cfg.stages
    }


# --- where a stage's runs run (homelab#4677) ---

RUN_IMAGE = "ghcr.io/sometimeskind/factory-run:latest@sha256:" + "a" * 64


def placed(where, runner):
    """The committed definition with the work stage's `runs_on` and the [runner] section given."""
    data, stages = copy.deepcopy(raw()), copy.deepcopy(raw_stages())
    data["runner"] = runner
    stages["work"]["runs_on"] = where
    return parse(data, stages)


def test_no_committed_stage_runs_on_silhouette():
    # Moving one there is a change of its own, which changes this test with it.
    assert {stage.runs_on for stage in config.load().stages.values()} == {"pilot"}


def test_a_stage_runs_on_silhouette_only_when_it_says_so():
    cfg = placed("silhouette", {"run_image": RUN_IMAGE})
    assert (cfg.stages["work"].runs_on, cfg.run_image) == ("silhouette", RUN_IMAGE)
    assert {stage.runs_on for name, stage in cfg.stages.items() if name != "work"} == {"pilot"}
    # On pilot no image is needed.
    cfg = placed("pilot", {})
    assert (cfg.stages["work"].runs_on, cfg.run_image) == ("pilot", None)


def test_a_stage_on_silhouette_with_no_run_image_is_refused():
    with pytest.raises(config.ConfigError, match=r"stages/work.*needs \[runner\] run_image"):
        placed("silhouette", {"continuation": "resume"})


@pytest.mark.parametrize("where", ["silhouette", "pilot"])
@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/sometimeskind/factory-run:latest",
        "ghcr.io/sometimeskind/factory-run",
        "ghcr.io/sometimeskind/factory-run@sha256:" + "a" * 63,
        "ghcr.io/sometimeskind/homelab-ci@sha256:" + "a" * 64,
        "docker.io/sometimeskind/factory-run@sha256:" + "a" * 64,
        "",
    ],
    ids=["a-tag", "bare", "a-short-digest", "another-image", "another-registry", "empty"],
)
def test_a_run_image_that_is_not_named_by_its_digest_is_refused(where, image):
    with pytest.raises(config.ConfigError, match="run_image is .* by its digest"):
        placed(where, {"run_image": image})


@pytest.mark.parametrize("where", ["Silhouette", "homelab", "", True])
def test_a_stage_on_another_host_is_refused(where):
    with pytest.raises(config.ConfigError, match="runs_on"):
        placed(where, {"run_image": RUN_IMAGE})


def test_a_stage_without_a_token_gets_none():
    stages = copy.deepcopy(raw_stages())
    del stages["deploy-check"]["token"]
    assert parse(stages=stages).stages["deploy-check"].token is None


def test_a_level_github_accepts_beyond_read_and_write_is_accepted():
    stages = copy.deepcopy(raw_stages())
    stages["work"]["token"]["permissions"]["repository_projects"] = "admin"
    assert parse(stages=stages).stages["work"].token.permissions["repository_projects"] == "admin"


def test_a_stage_directory_without_a_stage_toml_is_refused(tmp_path):
    (tmp_path / "stages" / "assess").mkdir(parents=True)
    with pytest.raises(config.ConfigError, match="no stage.toml"):
        config.read_stages(tmp_path / "stages")


# --- the satellite chain's table (#3477) ---

ROOT = config.DEFAULT_PATH.parent.parent
OUR_IMAGE = re.compile(r"ghcr\.io/sometimeskind/([a-z0-9][a-z0-9._-]*)(?::[A-Za-z0-9_.-]+)?@sha256:")


def chain_entry(data, name):
    return next(entry for entry in data["chain"]["images"] if entry["name"] == name)


def built_in_homelab(data, **change):
    """mail-sync as an image homelab builds itself, which needs a path."""
    chain_entry(data, "mail-sync").update({"repo": "sometimeskind/homelab", "path": "docker/mail-sync/", **change})


def test_the_committed_chain_maps_each_satellite_image_to_its_repo():
    chain = config.load().chain
    assert chain.registry == "ghcr.io/sometimeskind" and chain.digest_wait == timedelta(hours=3)
    satellites = {image.name: (image.repo, image.workflow) for image in chain.images if image.path is None}
    assert satellites == {
        "document-pipeline": ("sometimeskind/document-pipeline", "CI"),
        "music-pipeline": ("sometimeskind/music-pipeline", "CI"),
        "music-mcp": ("sometimeskind/music-pipeline", "CI"),
        "omada-exporter": ("sometimeskind/omada-exporter", "Docker"),
        "bridge-monitor": ("sometimeskind/bridge-monitor", "CI"),
        "transaction-pipeline": ("sometimeskind/transaction-pipeline", "CI"),
        "meals-mcp": ("sometimeskind/meals-mcp", "CI"),
        "factory-gateway": ("sometimeskind/factory-gateway", "CI"),
        # homelab#3864: a board change goes live through its own Renovate digest PR.
        "factory-board": ("sometimeskind/factory-board", "CI"),
        # homelab#3152: a workflow for each, so a merge that changes none builds none.
        "goimapnotify": ("sometimeskind/homelab-images", "goimapnotify"),
        "calendar-sync": ("sometimeskind/homelab-images", "calendar-sync"),
        "etcd-backup": ("sometimeskind/homelab-images", "etcd-backup"),
        "mail-sync": ("sometimeskind/homelab-images", "mail-sync"),
        "proton-bridge": ("sometimeskind/homelab-images", "proton-bridge"),
    }
    assert len(satellites) == len(chain.images)
    assert "factory-board" not in chain.outside
    # One merge in music-pipeline builds both its images.
    assert [image.name for image in chain.of("sometimeskind/music-pipeline")] == ["music-pipeline", "music-mcp"]


@homelab_tree_only
def test_each_image_of_ours_the_cluster_pins_is_in_the_chain_or_named_outside_it():
    chain = config.load().chain
    pinned = {name for path in (ROOT / "kubernetes").rglob("*.yaml") for name in OUR_IMAGE.findall(path.read_text())}
    assert pinned and pinned == {image.name for image in chain.images} | set(chain.outside)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda d: d.pop("chain"), "registry"),
        (lambda d: d["chain"].update(registry="docker.io/sometimeskind"), "ghcr.io"),
        (lambda d: d["chain"].update(digest_wait_hours=0), "digest_wait_hours"),
        (lambda d: d["chain"].update(digest_wait_hours=25), "digest_wait_hours"),
        (lambda d: d["chain"].update(digest_wait_hours="3"), "digest_wait_hours"),
        (lambda d: d["chain"].update(wait_hours=3), "unknown"),
        (lambda d: d["chain"]["outside"].append("Proton Bridge"), "not an image's name"),
        (lambda d: d["chain"]["outside"].append("music-mcp"), "twice"),
        (lambda d: d["chain"]["images"].append(dict(chain_entry(d, "meals-mcp"))), "twice"),
        (lambda d: chain_entry(d, "meals-mcp").update(repo="sometimeskind/made-up"), "not listed"),
        (lambda d: chain_entry(d, "meals-mcp").update(path="docker/meals-mcp/"), "takes no path"),
        (lambda d: chain_entry(d, "meals-mcp").update(workflow=" "), "no workflow"),
        (lambda d: chain_entry(d, "meals-mcp").update(built_by="CI"), "unknown"),
        (lambda d: chain_entry(d, "mail-sync").update(repo="sometimeskind/homelab"), "needs a path"),
        (lambda d: built_in_homelab(d, path="docker/mail-sync"), "needs a path"),
        # A change under a deploy path deploys itself.
        (lambda d: built_in_homelab(d, path="kubernetes/stalwart/"), "needs a path"),
        (lambda d: d["chain"].update(images=["mail-sync"]), "tables"),
        (lambda d: d["chain"]["unattested"].append("made-up"), "unattested"),
        (lambda d: d["chain"]["unattested"].append("mail-sync"), "unattested"),
        (lambda d: d["chain"]["unattested"].append(["mail-sync"]), "unattested"),
        (lambda d: d["chain"].pop("unattested"), "unattested"),
        # An image that names no workflow_file is exempt, or nothing could merge.
        (lambda d: (chain_entry(d, "mail-sync").pop("workflow_file"), d["chain"]["unattested"].remove("mail-sync")), "mail-sync: neither"),
        (lambda d: chain_entry(d, "meals-mcp").update(workflow_file="../ci.yml"), "file name"),
        (lambda d: chain_entry(d, "meals-mcp").update(branch="refs/heads/main"), "branch's name"),
        # An image homelab doesn't pin (homelab#4864) is there to be verified, so it is never exempt.
        (lambda d: d["chain"]["attest_only"][0].pop("workflow_file"), "workflow_file"),
        (lambda d: d["chain"]["attest_only"][0].update(workflow_file="../ci.yml"), "file name"),
        (lambda d: d["chain"]["attest_only"][0].update(path="rooms/"), "unknown"),
        (lambda d: d["chain"]["attest_only"][0].update(repo="sometimeskind/made-up"), "not listed"),
        (lambda d: d["chain"]["attest_only"][0].update(name="meals-mcp"), "twice"),
        (lambda d: d["chain"]["attest_only"][0].update(branch="--repo"), "branch's name"),
        (lambda d: d["chain"]["unattested"].append("room-session"), "unattested"),
        (lambda d: d["chain"].update(attest_only=["room-session"]), "tables"),
    ],
)
def test_a_wrong_chain_table_is_refused(change, says):
    data = copy.deepcopy(raw())
    change(data)
    with pytest.raises(config.ConfigError, match=says):
        parse(data)


def test_an_image_homelab_builds_itself_is_taken_with_a_path():
    # No committed image is one since homelab#3152: the wrong ones above fail on the path alone.
    data = copy.deepcopy(raw())
    built_in_homelab(data)
    assert [image.path for image in parse(data).chain.of("sometimeskind/homelab")] == ["docker/mail-sync/"]


def test_a_config_without_a_chain_chains_nothing():
    # The tests' own configs, and any built in code, leave every merge's deploy check as before.
    assert config.Chain().images == () and config.Chain().of("sometimeskind/music-pipeline") == ()


# --- the merge script's switch ---


def test_the_committed_definition_merges_in_every_repo_for_real():
    # factory-board too since homelab#3254's design: its CODEOWNERS owns every path, so the
    # operator's approval of the head comes first.
    cfg = config.load()
    assert cfg.merge_mode == "run"
    assert [repo.name for repo in cfg.repos if not repo.merge] == []


def test_the_committed_definition_asks_approval_for_code_owned_prs_only():
    # Lifted 2026-11-30 (#3275), once deploy-check reads the alert state.
    assert config.load().approve_every_pr is False


def test_the_committed_definition_asks_approval_for_every_factory_board_gateway_and_program_pr():
    # homelab#3254: the board's repo merges through the factory, never on its CODEOWNERS alone;
    # so does the tool gateway's (homelab#3241), which holds a cluster write credential, and
    # the working rooms' code (homelab#3997), which settles the operator's sessions' approvals,
    # and the factory's own program, which the tick on pilot runs from its trunk.
    assert [repo.name for repo in config.load().repos if repo.approve_every_pr] == [
        "sometimeskind/factory-board", "sometimeskind/factory-gateway", "sometimeskind/agent-matrix",
        "sometimeskind/factory",
    ]


def test_a_repos_approve_every_pr_must_be_a_bool():
    data = copy.deepcopy(raw())
    data["github"]["repos"][0]["approve_every_pr"] = "yes"
    with pytest.raises(config.ConfigError, match="approve_every_pr must be a bool"):
        parse(data)


def test_without_the_key_only_code_owned_prs_need_the_approval():
    data = raw()
    data["merge"].pop("approve_every_pr")
    assert parse(data).approve_every_pr is False


def test_a_repo_without_the_key_is_not_merged_in():
    data = copy.deepcopy(raw())
    data["github"]["repos"][1].pop("merge")
    assert not parse(data).repos[1].merge


@pytest.mark.parametrize("mode", ["off", "dry-run", "run"])
def test_each_merge_mode_is_accepted(mode):
    data = copy.deepcopy(raw())
    data["merge"]["mode"] = mode
    assert parse(data).merge_mode == mode


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["merge"].update(mode="live"),
        lambda d: d["merge"].update(repos=["sometimeskind/homelab"]),
        lambda d: d.pop("merge"),
        lambda d: d["github"]["repos"][0].update(merge="yes"),
        lambda d: d["github"]["repos"][0].update(merges=True),
        # Only the dispatcher's read shows the pause.
        lambda d: d["dispatcher"].update(mode="off"),
    ],
)
def test_a_wrong_merge_definition_is_refused(change):
    data = copy.deepcopy(raw())
    change(data)
    with pytest.raises(config.ConfigError):
        parse(data)


def test_merge_off_takes_a_dispatcher_that_is_off():
    data = copy.deepcopy(raw())
    data["merge"]["mode"] = "off"
    data["dispatcher"]["mode"] = "off"
    assert parse(data).merge_mode == "off"
