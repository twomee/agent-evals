"""Guardrails on template.yaml for mistakes AWS accepts silently."""

import re
from pathlib import Path

import pytest
from cfn_yaml import load_template

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "template.yaml"


@pytest.fixture(scope="module")
def template():
    return load_template(TEMPLATE_PATH)


def _of_type(template, resource_type):
    return {name: r for name, r in template["Resources"].items() if r["Type"] == resource_type}


def _flows(client_props):
    flows = client_props["ExplicitAuthFlows"]
    if "If" in flows:  # !If [condition, when_true, when_false]
        _, when_true, when_false = flows["If"]
        return {"true": set(when_true), "false": set(when_false)}
    return {"always": set(flows)}


# ---------------------------------------------------------------- ADR 0002: `sub` is the user ID
def test_user_pools_survive_stack_deletion_and_replacement(template):
    # A new pool means new `sub` values: every order keyed by an old one would be orphaned.
    pools = _of_type(template, "AWS::Cognito::UserPool")
    assert pools, "expected a user pool"
    for name, pool in pools.items():
        assert pool.get("DeletionPolicy") == "Retain", name
        assert pool.get("UpdateReplacePolicy") == "Retain", name


def test_orders_survive_stack_deletion_and_replacement(template):
    orders = template["Resources"]["OrdersTable"]
    assert orders.get("DeletionPolicy") == "Retain"
    assert orders.get("UpdateReplacePolicy") == "Retain"


def test_no_public_sign_up(template):
    for name, pool in _of_type(template, "AWS::Cognito::UserPool").items():
        assert pool["Properties"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True, name


# ---------------------------------------------------------------- app clients
def test_browser_clients_have_no_secret_and_hide_which_users_exist(template):
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        props = client["Properties"]
        assert props["GenerateSecret"] is False, name
        assert props["PreventUserExistenceErrors"] == "ENABLED", name


def test_password_sign_in_is_off_unless_explicitly_allowed(template):
    # USER_PASSWORD_AUTH sends the password itself to Cognito. Fine for a CLI test user in dev,
    # but the default (and prod) must be SRP only.
    param = template["Parameters"]["AllowPasswordSignInFromCli"]
    assert param["Default"] == "false"
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        flows = _flows(client["Properties"])
        assert "ALLOW_USER_PASSWORD_AUTH" not in flows.get("false", set()), name
        assert "ALLOW_USER_PASSWORD_AUTH" not in flows.get("always", set()), name
        for allowed in flows.values():
            assert "ALLOW_USER_SRP_AUTH" in allowed, name


def _actions(function_props):
    actions = set()
    for policy in function_props.get("Policies", []):
        for statement in policy.get("Statement", []):
            action = statement["Action"]
            actions |= set(action if isinstance(action, list) else [action])
    return actions


# ---------------------------------------------------------------- the get_order tool
def test_orders_are_partitioned_by_owner(template):
    # ADR 0002: userId first, so no read can leave the caller's own partition.
    keys = template["Resources"]["OrdersTable"]["Properties"]["KeySchema"]
    assert keys == [
        {"AttributeName": "userId", "KeyType": "HASH"},
        {"AttributeName": "orderId", "KeyType": "RANGE"},
    ]


def test_get_order_can_only_read_one_item(template):
    props = template["Resources"]["GetOrderFunction"]["Properties"]
    assert _actions(props) == {"dynamodb:GetItem"}


def test_functions_are_not_invokable_by_other_accounts_or_services(template):
    # Who may call a tool is decided by IAM inside this account (later: the Gateway role).
    assert not _of_type(template, "AWS::Lambda::Permission")


def test_every_function_logs_to_a_log_group_with_retention(template):
    log_groups = _of_type(template, "AWS::Logs::LogGroup")
    for name, function in _of_type(template, "AWS::Serverless::Function").items():
        group = function["Properties"]["LoggingConfig"]["LogGroup"]["Ref"]
        assert log_groups[group]["Properties"]["RetentionInDays"] <= 30, name


def test_tokens_are_short_lived(template):
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        props = client["Properties"]
        assert props["TokenValidityUnits"]["AccessToken"] == "minutes", name
        assert props["AccessTokenValidity"] <= 60, name
        assert props["IdTokenValidity"] <= 60, name


# ---------------------------------------------------------------- the agent on AgentCore Runtime
def _role_statements(role):
    return [
        s
        for policy in role["Properties"]["Policies"]
        for s in policy["PolicyDocument"]["Statement"]
    ]


def _as_list(value):
    return value if isinstance(value, list) else [value]


AGENT_ROLES = ["AgentRuntimeRole", "ScratchRuntimeRole"]
RUNTIMES = {
    "AgentRuntime": "runtime_main.py",
    "ScratchRuntime": "scratch_runtime_main.py",
    "LangGraphRuntime": "scratch_runtime_main.py",
}
# Which zip (scripts/package_agent.py PACKAGES) each Runtime runs.
RUNTIME_PACKAGES = {
    "AgentRuntime": "support",
    "ScratchRuntime": "scratch",
    "LangGraphRuntime": "scratch",
}
OTEL_WRAPPER = "opentelemetry-instrument"


@pytest.mark.parametrize("role_name", AGENT_ROLES)
def test_agent_role_can_only_be_taken_by_agentcore_in_this_account(template, role_name):
    trust = template["Resources"][role_name]["Properties"]["AssumeRolePolicyDocument"]
    (statement,) = trust["Statement"]
    assert statement["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert statement["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def _bedrock_statements(role):
    return [
        s
        for s in _role_statements(role)
        if any(a.startswith("bedrock") for a in _as_list(s["Action"]))
    ]


def test_hand_built_role_may_invoke_but_not_stream(template):
    # Converse doesn't stream (decision 15): the streaming action would be unused access.
    bedrock = _bedrock_statements(template["Resources"]["ScratchRuntimeRole"])
    assert {a for s in bedrock for a in _as_list(s["Action"])} == {"bedrock:InvokeModel"}
    assert len(bedrock) == 3  # profile, model in its region, model wherever global routing goes


def test_agent_role_may_invoke_models_and_nothing_else_in_bedrock(template):
    role = template["Resources"]["AgentRuntimeRole"]
    bedrock = [
        s
        for s in _role_statements(role)
        if any(a.startswith("bedrock") for a in _as_list(s["Action"]))
    ]
    actions = {a for s in bedrock for a in _as_list(s["Action"])}
    assert actions == {"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"}
    for statement in bedrock:
        # Every model statement names one model, never "any model".
        assert "*" not in statement["Resource"]["Sub"], statement["Sid"]


@pytest.mark.parametrize("role_name", AGENT_ROLES)
def test_the_global_model_is_only_reachable_through_our_profile(template, role_name):
    role = template["Resources"][role_name]
    (global_model,) = [
        s for s in _role_statements(role) if s.get("Sid") == "TheModelWhereverGlobalRoutingSendsIt"
    ]
    assert global_model["Condition"]["StringEquals"]["aws:RequestedRegion"] == "unspecified"
    assert "bedrock:InferenceProfileArn" in global_model["Condition"]["StringLike"]


@pytest.mark.parametrize("role_name", AGENT_ROLES)
def test_no_wildcard_actions_in_the_agent_role(template, role_name):
    role = template["Resources"][role_name]
    for statement in _role_statements(role):
        for action in _as_list(statement["Action"]):
            assert not action.endswith("*"), action


@pytest.mark.parametrize(("runtime_name", "entry_point"), RUNTIMES.items())
def test_runtime_runs_our_entry_point_with_the_model_from_parameters(
    template, runtime_name, entry_point
):
    props = template["Resources"][runtime_name]["Properties"]
    code = props["AgentRuntimeArtifact"]["CodeConfiguration"]
    # Our file runs last; the only thing AgentCore allows in front of it is the OTel wrapper.
    assert code["EntryPoint"][-1] == entry_point
    assert code["EntryPoint"][:-1] in ([], [OTEL_WRAPPER])
    assert code["Runtime"] == "PYTHON_3_12"
    # Both agents get the same model and tools, so the comparison is about the loop only.
    # (The hand-built one has more: its sessions settings, tested below.)
    assert (
        props["EnvironmentVariables"].items()
        >= {
            "MODEL_REGION": {"Ref": "ModelRegion"},
            "MODEL_ID": {"Ref": "ModelInferenceProfile"},
            "GATEWAY_URL": {"GetAtt": "Gateway.GatewayUrl"},
        }.items()
    )


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_runtime_python_matches_the_packaging_script(template, runtime_name):
    import package_agent

    runtime = template["Resources"][runtime_name]["Properties"]["AgentRuntimeArtifact"]
    expected = "PYTHON_" + package_agent.PYTHON_VERSION.replace(".", "_")
    assert runtime["CodeConfiguration"]["Runtime"] == expected


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_runtime_accepts_only_tokens_from_our_pool_and_client(template, runtime_name):
    # Arrow 2: people call the agent with a Cognito access token, never with IAM credentials.
    jwt = template["Resources"][runtime_name]["Properties"]["AuthorizerConfiguration"][
        "CustomJWTAuthorizer"
    ]
    assert "${UserPool}" in jwt["DiscoveryUrl"]["Sub"]
    assert jwt["DiscoveryUrl"]["Sub"].endswith("/.well-known/openid-configuration")
    assert jwt["AllowedClients"] == [{"Ref": "UserPoolClient"}]


def test_discovery_url_output_matches_what_the_runtime_trusts(template):
    runtime_url = template["Resources"]["AgentRuntime"]["Properties"]["AuthorizerConfiguration"][
        "CustomJWTAuthorizer"
    ]["DiscoveryUrl"]
    assert template["Outputs"]["DiscoveryUrl"]["Value"] == runtime_url


# ---------------------------------------------------------------- the Gateway (issue #11)
def _jwt_authorizer(resource):
    return resource["Properties"]["AuthorizerConfiguration"]["CustomJWTAuthorizer"]


def test_gateway_trusts_exactly_what_the_runtime_trusts(template):
    gateway = template["Resources"]["Gateway"]
    runtime = template["Resources"]["AgentRuntime"]
    assert gateway["Properties"]["AuthorizerType"] == "CUSTOM_JWT"
    assert _jwt_authorizer(gateway) == _jwt_authorizer(runtime)


def test_gateway_role_may_only_invoke_its_interceptor_and_the_tool(template):
    role = template["Resources"]["GatewayRole"]
    statements = _role_statements(role)
    assert [_as_list(s["Action"]) for s in statements] == [["lambda:InvokeFunction"]]
    assert _as_list(statements[0]["Resource"]) == [
        {"GetAtt": "IdentityInterceptorFunction.Arn"},
        {"GetAtt": "GetOrderFunction.Arn"},
    ]


def test_gateway_role_can_only_be_taken_by_agentcore_in_this_account(template):
    trust = template["Resources"]["GatewayRole"]["Properties"]["AssumeRolePolicyDocument"]
    (statement,) = trust["Statement"]
    assert statement["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert statement["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def _tool_schemas(template):
    targets = _of_type(template, "AWS::BedrockAgentCore::GatewayTarget")
    return [
        tool
        for target in targets.values()
        for tool in target["Properties"]["TargetConfiguration"]["Mcp"]["Lambda"]["ToolSchema"][
            "InlinePayload"
        ]
    ]


def test_the_model_never_sees_a_user_id_argument(template):
    # ADR 0002: the model chooses WHAT to look up, never FOR WHOM. The interceptor adds userId.
    tools = _tool_schemas(template)
    assert tools, "expected at least one tool"
    for tool in tools:
        arguments = {name.lower() for name in tool["InputSchema"]["Properties"]}
        assert not arguments & {"userid", "user_id", "sub", "email", "customerid"}, tool["Name"]


def test_get_order_takes_only_an_order_id(template):
    (tool,) = [t for t in _tool_schemas(template) if t["Name"] == "get_order"]
    assert set(tool["InputSchema"]["Properties"]) == {"orderId"}
    assert tool["InputSchema"]["Required"] == ["orderId"]


def test_targets_call_tools_as_the_gateway_role(template):
    for name, target in _of_type(template, "AWS::BedrockAgentCore::GatewayTarget").items():
        providers = target["Properties"]["CredentialProviderConfigurations"]
        assert providers == [{"CredentialProviderType": "GATEWAY_IAM_ROLE"}], name


# ---------------------------------------------------------------- the interceptor (IDOR fix)
def test_no_gateway_without_its_identity_interceptor(template):
    # 2026-12-04: a Gateway deployed without the interceptor let any signed-in caller pass
    # another user's ID. The guard must ship in the same change as every Gateway.
    gateways = _of_type(template, "AWS::BedrockAgentCore::Gateway")
    assert gateways
    for name, gateway in gateways.items():
        configs = gateway["Properties"].get("InterceptorConfigurations", [])
        request = [c for c in configs if "REQUEST" in c["InterceptionPoints"]]
        assert len(request) == 1, name
        assert request[0]["Interceptor"]["Lambda"]["Arn"] == {
            "GetAtt": "IdentityInterceptorFunction.Arn"
        }
        assert request[0]["InputConfiguration"]["PassRequestHeaders"] is True, name


def test_interceptor_trusts_the_same_pool_and_client_as_the_gateway(template):
    env = template["Resources"]["IdentityInterceptorFunction"]["Properties"]["Environment"][
        "Variables"
    ]
    discovery = _jwt_authorizer(template["Resources"]["Gateway"])["DiscoveryUrl"]["Sub"]
    assert discovery == env["COGNITO_ISSUER"]["Sub"] + "/.well-known/openid-configuration"
    assert (
        env["APP_CLIENT_ID"]
        == _jwt_authorizer(template["Resources"]["Gateway"])["AllowedClients"][0]
    )


def test_interceptor_calls_no_aws_api(template):
    assert "Policies" not in template["Resources"]["IdentityInterceptorFunction"]["Properties"]


# ---------------------------------------------------------------- packaging: least code
SRC = TEMPLATE_PATH.parent / "src"


def test_every_function_is_built_by_its_own_makefile_target(template):
    makefile = (SRC / "Makefile").read_text()
    for name, function in _of_type(template, "AWS::Serverless::Function").items():
        assert function["Metadata"]["BuildMethod"] == "makefile", name
        assert f"build-{name}:" in makefile, name


def test_get_order_ships_neither_the_agent_nor_the_interceptor():
    makefile = (SRC / "Makefile").read_text()
    target = makefile.split("build-GetOrderFunction:")[1].split("\nbuild-")[0]
    assert "cp -r common tools " in target
    assert "agent" not in target and "interceptors" not in target and "INSTALL" not in target


def test_interceptor_requirements_match_the_lock_file():
    import shutil
    import subprocess

    uv = shutil.which("uv")
    assert uv, "uv is needed to check the lock file"
    exported = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            uv,
            "export",
            "--locked",
            "--only-group",
            "interceptor",
            "--no-hashes",
            "--no-emit-project",
        ],
        cwd=TEMPLATE_PATH.parent,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pins = lambda text: sorted(line for line in text.splitlines() if "==" in line)  # noqa: E731
    committed = (SRC / "interceptors" / "requirements.txt").read_text()
    assert pins(committed) == pins(exported), "run: uv export --locked --only-group interceptor ..."


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_runtime_forwards_only_the_authorization_header(template, runtime_name):
    # The agent calls the Gateway with the customer's own token (arrow 4); nothing else passes.
    config = template["Resources"][runtime_name]["Properties"]["RequestHeaderConfiguration"]
    assert config == {"RequestHeaderAllowlist": ["Authorization"]}


def test_the_role_each_runtime_runs_as(template):
    roles = {
        name: template["Resources"][name]["Properties"]["RoleArn"]["GetAtt"] for name in RUNTIMES
    }
    assert roles == {
        "AgentRuntime": "AgentRuntimeRole.Arn",
        "ScratchRuntime": "ScratchRuntimeRole.Arn",
        # The same code but the loop, so the same permissions.
        "LangGraphRuntime": "ScratchRuntimeRole.Arn",
    }


def test_scratch_code_key_matches_what_the_packager_prints(template):
    import re

    import package_agent

    pattern = template["Parameters"]["ScratchCodeKey"]["AllowedPattern"]
    assert re.fullmatch(pattern, package_agent.s3_key("a" * 64, "scratch"))


# ---------------------------------------------------------------- step 3: sessions
def _policy(template, name, role_name="ScratchRuntimeRole"):
    role = template["Resources"][role_name]["Properties"]
    return next(p for p in role["Policies"] if p["PolicyName"] == name)["PolicyDocument"]


def test_sessions_are_keyed_by_user_then_session_and_expire(template):
    table = template["Resources"]["SessionsTable"]["Properties"]
    keys = {k["KeyType"]: k["AttributeName"] for k in table["KeySchema"]}
    assert keys == {"HASH": "PK", "RANGE": "SK"}
    # The name sessions.py writes; any other name and nothing is ever deleted.
    assert table["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}
    assert "TableName" not in table  # replaceable without a name collision


@pytest.mark.parametrize("role_name", AGENT_ROLES)
def test_agents_may_only_load_and_save_turns_in_the_sessions_table(template, role_name):
    statements = _policy(template, "sessions-table", role_name)["Statement"]
    assert statements == [
        {
            "Effect": "Allow",
            "Action": ["dynamodb:Query", "dynamodb:PutItem"],
            "Resource": {"GetAtt": "SessionsTable.Arn"},
        }
    ]


@pytest.mark.parametrize("role_name", AGENT_ROLES)
def test_no_other_policy_of_an_agents_role_touches_dynamodb(template, role_name):
    role = template["Resources"][role_name]["Properties"]
    for policy in role["Policies"]:
        if policy["PolicyName"] == "sessions-table":
            continue
        assert "dynamodb" not in str(policy), policy["PolicyName"]


@pytest.mark.parametrize(
    ("runtime_name", "package"),
    [
        ("AgentRuntime", "strands_agent"),
        ("ScratchRuntime", "scratch_agent"),
        ("LangGraphRuntime", "scratch_agent"),
    ],
)
def test_each_runtime_sets_every_setting_its_code_requires(template, runtime_name, package):
    # A setting the code requires but the template forgets is a Runtime that never starts.
    settings = (TEMPLATE_PATH.parent / f"src/{package}/settings.py").read_text()
    required = set(re.findall(r'require_env\("([A-Z_]+)"\)', settings))
    provided = set(template["Resources"][runtime_name]["Properties"]["EnvironmentVariables"])
    assert required - provided == {"AWS_REGION"}  # the only one the Runtime sets itself


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_agents_verify_tokens_against_what_their_runtime_trusts(template, runtime_name):
    runtime = template["Resources"][runtime_name]["Properties"]
    env = runtime["EnvironmentVariables"]
    trusted = runtime["AuthorizerConfiguration"]["CustomJWTAuthorizer"]
    assert env["COGNITO_ISSUER"] == template["Outputs"]["Issuer"]["Value"]
    assert [env["APP_CLIENT_ID"]] == trusted["AllowedClients"]
    assert env["SESSIONS_TABLE"] == {"Ref": "SessionsTable"}


def _traced_runtimes(template):
    return [
        name
        for name in RUNTIMES
        if template["Resources"][name]["Properties"]["AgentRuntimeArtifact"]["CodeConfiguration"][
            "EntryPoint"
        ][0]
        == OTEL_WRAPPER
    ]


def test_the_strands_agent_is_traced(template):
    assert "AgentRuntime" in _traced_runtimes(template)


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_traced_runtimes_never_log_prompts_tool_results_or_answers(template, runtime_name):
    # ADOT defaults content capture to "true" on AgentCore (setdefault, so ours wins). On, it
    # writes the user's question, the order data and the answer to the logs (seen 2026-12-13).
    if runtime_name not in _traced_runtimes(template):
        pytest.skip("not traced")
    env = template["Resources"][runtime_name]["Properties"]["EnvironmentVariables"]
    assert env.get("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT") == "false"
    # Strands' own span events: an empty unredacted list redacts them all.
    assert env.get("OTEL_SEMCONV_STABILITY_OPT_IN") == "gen_ai_unredacted_attributes="


@pytest.mark.parametrize("runtime_name", RUNTIMES)
def test_traced_runtimes_ship_the_wrapper_they_start_with(template, runtime_name):
    # Without ADOT in the zip, opentelemetry-instrument doesn't exist and the Runtime never starts.
    import package_agent

    if runtime_name not in _traced_runtimes(template):
        pytest.skip("not traced")
    group = package_agent.PACKAGES[RUNTIME_PACKAGES[runtime_name]].group
    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    deps = pyproject.split(f"\n{group} = [")[1].split("]")[0]
    assert '"aws-opentelemetry-distro' in deps


def test_the_trace_key_is_generated_and_kept(template):
    secret = template["Resources"]["TraceHmacKey"]
    assert secret["Type"] == "AWS::SecretsManager::Secret"
    # Generated by AWS: never a literal in the template, so no one ever sees it.
    assert "SecretString" not in secret["Properties"]
    assert secret["Properties"]["GenerateSecretString"]["PasswordLength"] >= 32
    # A new key would make ids in old traces unmatchable with new ones.
    assert secret["DeletionPolicy"] == "Retain"
    assert secret["UpdateReplacePolicy"] == "Retain"


def test_hand_built_role_may_only_read_the_trace_key(template):
    statements = _policy(template, "trace-hmac-key")["Statement"]
    assert statements == [
        {
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": {"Ref": "TraceHmacKey"},
        }
    ]


def test_no_other_policy_touches_secrets_manager(template):
    for role_name in AGENT_ROLES:
        for policy in template["Resources"][role_name]["Properties"]["Policies"]:
            if policy["PolicyName"] == "trace-hmac-key":
                continue
            assert "secretsmanager" not in str(policy), (role_name, policy["PolicyName"])


def test_the_two_runtimes_of_one_zip_differ_only_in_their_loop(template):
    env = {
        name: template["Resources"][name]["Properties"]["EnvironmentVariables"]
        for name in ("ScratchRuntime", "LangGraphRuntime")
    }
    assert env["ScratchRuntime"]["AGENT_LOOP"] == "hand-built"
    assert env["LangGraphRuntime"]["AGENT_LOOP"] == "langgraph"
    changed = {k for k, v in env["LangGraphRuntime"].items() if env["ScratchRuntime"].get(k) != v}
    assert changed == {"AGENT_LOOP", "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS", "LANGSMITH_TRACING"}


def test_langgraph_runs_are_not_traced_by_aws_or_sent_to_langsmith(template):
    # AWS's LangChain instrumentation writes the whole conversation on its span, whatever the
    # content switches say (seen locally, 2026-12-25).
    from amazon.opentelemetry.distro import aws_opentelemetry_distro

    env = template["Resources"]["LangGraphRuntime"]["Properties"]["EnvironmentVariables"]
    ours = set(env["OTEL_PYTHON_DISABLED_INSTRUMENTATIONS"].split(","))
    assert "aws_langchain" in ours
    # Our list replaces the distro's default one, so it must still hold all of that.
    source = Path(aws_opentelemetry_distro.__file__).read_text()
    default = source.split("setdefault(\n                OTEL_PYTHON_DISABLED_INSTRUMENTATIONS,")[1]
    default = "".join(re.findall(r'"([^"]*)"', default.split(")")[0]))
    assert set(default.split(",")) <= ours and "http" in default
    assert env["LANGSMITH_TRACING"] == "false"


def test_every_agent_is_traced(template):
    assert sorted(_traced_runtimes(template)) == sorted(RUNTIMES)


def test_idle_sessions_are_closed_after_two_minutes(template):
    # A waiting session is billed for its memory, and every eval question opens a session of its
    # own. AWS's default is 15 minutes: that was most of the bill on 2026-12-25.
    for name in RUNTIMES:
        lifecycle = template["Resources"][name]["Properties"].get("LifecycleConfiguration", {})
        assert lifecycle.get("IdleRuntimeSessionTimeout") == 120, name
