"""Host policy for legacy Team records during retirement."""

# This release boundary takes precedence over old .env files and saved plans.
HISTORY_ONLY = True
NOTICE = "旧版 Team 功能已关闭，历史记录仅供查看。请新建普通会话使用原生协作。"


def team_planning(state):
    return state["mode"] == "planning" and state["target"] == "team"


def team_conversation(repository, conversation_id):
    return (
        repository.get_active_team_run_for_conversation(conversation_id) is not None
        or team_planning(repository.planning_state(conversation_id))
    )


def team_plan(repository, plan):
    payload = plan["payload"]
    return bool(
        plan.get("team_run_id")
        or payload.get("target") == "team"
        or payload.get("existing_team_id")
        or "team_input" in payload
        or team_conversation(repository, plan["conversation_id"])
    )
