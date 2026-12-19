# 14 源码精读 · 值班记录里只有一句“改失败了”

[返回本章案例](../14-troubleshooting.md) · [全书目录](../README.md)

先找调用参数和对应结果，再看有没有实际派发、待决审批或拒绝原因。另起一列记录会话能否继续写。最后回读目标文件。如果没有足够材料把两个症状连起来，就分别写出尚缺的证据。

1. [参数错误能不能直接回到模型](#node-1)
2. [区分拒绝、待决和中断](#node-2)
3. [恢复后少一个字段就是损坏吗](#node-3)
4. [看得到历史，为什么继续不了](#node-4)

<a id="node-1"></a>

## 1. 参数错误能不能直接回到模型

在同一批里放一个合法调用和一个非法调用。批次存在运行时派发只能证明有成员进入执行，无法证明错误的那一项也执行了。按调用 ID 匹配断言才能分开两者。

测试 · [`harness/core/src/tests/acceptance_scenarios/tool_argument_validation.rs`](../../../harness/core/src/tests/acceptance_scenarios/tool_argument_validation.rs#L1-L387) · 第 1–387 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;

const SCHEMA_ERROR_PREFIX: &str = "tool arguments do not satisfy the declared input schema: ";

fn schema_error(detail: &str) -> String {
    format!("{SCHEMA_ERROR_PREFIX}{detail}")
}

// 导读 · 这些辅助断言比较追加与整体替换的准确内容。
// 导读 · 模型看见失败的方式也属于契约。
fn assert_exact_appended_model_input(action: &Value, messages: &[Value]) {
    assert_eq!(
        action["model_input"],
        json!({
            "messages": {
                "type": "append",
                "base_revision": 1,
                "revision": 2,
                "messages": messages,
            },
            "tool_catalog": {"type": "keep", "revision": 0},
        })
    );
}

fn assert_exact_replaced_model_input(action: &Value, messages: &[Value], tools: &Value) {
    assert_eq!(
        action["model_input"],
        json!({
            "messages": {
                "type": "replace",
                "revision": 1,
                "messages": messages,
            },
            "tool_catalog": {
                "type": "replace",
                "revision": 0,
                "tools": tools,
            },
        })
    );
}

///
/// *Prepare*: A direct provided tool declares a required string argument.
/// *Do*: The model calls it with a number instead.
/// *Assert*: Core emits only the retry model Action and appends the exact MCP-shaped failure without dispatching the provided tool.
///
#[test]
// 导读 · 对照错误结果与派发列表。
// 导读 · 两者可以同时表现为有反馈、没有执行。
fn invalid_direct_provided_tool_arguments_return_to_model_context_without_dispatch() {
    // Prepare
    let turn_id = "turn-invalid-provided-tool";
    let mut harness_config = config();
    harness_config.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "customers",
        "description": "Customer tools",
        "tools": [{
            "name": "select_customer",
            "description": "Select one customer",
            "input_schema": {
                "type": "object",
                "properties": {"customer_id": {"type": "string"}},
                "required": ["customer_id"],
                "additionalProperties": false,
            },
            "exposure": "direct",
        }],
    }]))
    .expect("provided tool configuration is valid");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "select the customer");
    let calls = vec![tool_call(
        "invalid-provided-call",
        "select_customer",
        json!({"customer_id": 7}),
    )];

    // Do
    let error = schema_error("at /customer_id: 7 is not of type \"string\"");
    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "invalid-provided-call"))
                .observe(tool_execution_finished(
                    turn_id,
                    "invalid-provided-call",
                    invalid_tool_call_result(&error),
                )),
        )
        .only_action();

    // Assert
    let expected_messages = [
        model_assistant_tool_calls(&calls),
        model_invalid_tool_call("invalid-provided-call", "select_customer", &error),
    ];
    runtime.assert_last_model_message_update(&retry, "append", &expected_messages);
    assert_exact_appended_model_input(&retry, &expected_messages);
}

///
/// *Prepare*: A direct provided tool whose input schema is `{}`, which accepts any value.
/// *Do*: The model calls it with a string, a list, a number or `null` instead of an object.
/// *Assert*: Core never dispatches the tool and returns the schema failure to the model.
///
#[test]
// 导读 · 值的形状不对与缺少字段是不同输入，先看原始参数再猜修复办法。
fn direct_call_with_a_value_other_than_an_object_returns_to_model_context_without_dispatch() {
    for arguments in [json!("x"), json!([1]), json!(5), json!(null)] {
        // Prepare
        let turn_id = "turn-non-object-arguments";
        let tool = json!({"name": "search", "exposure": "direct", "input_schema": {}});
        let mut harness_config = config();
        harness_config.capabilities.tool_groups = serde_json::from_value(json!([{
            "name": "customers",
            "description": "Customer tools",
            "tools": [tool],
        }]))
        .expect("provided tool configuration is valid");
        let mut runtime = SynchronousRuntime::new(harness_config);
        let first_completion = runtime.start_turn(turn_id, "search");
        let calls = vec![tool_call("non-object-call", "search", arguments.clone())];

        // Do
        let error = schema_error(&format!("{arguments} is not of type \"object\""));
        let retry = runtime
            .apply(
                tool_call_completion(action_id(&first_completion), calls.clone()),
                running(turn_id)
                    .dispatch(llm_call(1))
                    .observe(assistant_tool_calls_committed(
                        turn_id,
                        &first_completion,
                        &calls,
                    ))
                    .observe(tool_execution_started(turn_id, "non-object-call"))
                    .observe(tool_execution_finished(
                        turn_id,
                        "non-object-call",
                        invalid_tool_call_result(&error),
                    )),
            )
            .only_action();

        // Assert
        let expected_messages = [
            model_assistant_tool_calls(&calls),
            model_invalid_tool_call("non-object-call", "search", &error),
        ];
        runtime.assert_last_model_message_update(&retry, "append", &expected_messages);
    }
}

///
/// *Prepare*: A turn has the direct Runtime-owned `read_file` tool, which rejects unknown fields.
/// *Do*: The model calls it with `file_path` instead of `path`.
/// *Assert*: The error lists the fields the tool accepts and names the one the model most likely meant.
///
#[test]
// 导读 · 参数名错误时检查诊断有没有指明出错的键。
fn unknown_tool_argument_names_the_allowed_fields_and_the_likely_one() {
    // Prepare
    let turn_id = "turn-unknown-argument";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "read the file");
    let calls = vec![tool_call(
        "unknown-argument-call",
        "read_file",
        json!({"file_path": "notes.txt"}),
    )];

    // Do
    let error = schema_error(
        "Additional properties are not allowed ('file_path' was unexpected). Allowed fields: path, offset, limit. Use \"path\" instead of \"file_path\".",
    );
    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "unknown-argument-call"))
                .observe(tool_execution_finished(
                    turn_id,
                    "unknown-argument-call",
                    invalid_tool_call_result(&error),
                )),
        )
        .only_action();

    // Assert
    let expected_messages = [
        model_assistant_tool_calls(&calls),
        model_invalid_tool_call("unknown-argument-call", "read_file", &error),
    ];
    runtime.assert_last_model_message_update(&retry, "append", &expected_messages);
}

///
/// *Prepare*: A turn has the direct Runtime-owned `read_file` tool.
/// *Do*: The model supplies a numeric path that violates the compiled filesystem schema.
/// *Assert*: Core emits only the retry model Action and never dispatches a Runtime built-in Action.
///
#[test]
// 导读 · 再换成运行时工具，确认相似现象是否经过同一层。
fn invalid_direct_runtime_builtin_arguments_return_to_model_context_without_dispatch() {
    // Prepare
    let turn_id = "turn-invalid-runtime-tool";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "read the file");
    let calls = vec![tool_call(
        "invalid-runtime-call",
        "read_file",
        json!({"path": 7}),
    )];

    // Do
    let error = schema_error("at /path: 7 is not of type \"string\"");
    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "invalid-runtime-call"))
                .observe(tool_execution_finished(
                    turn_id,
                    "invalid-runtime-call",
                    invalid_tool_call_result(&error),
                )),
        )
        .only_action();

    // Assert
    let expected_messages = [
        model_assistant_tool_calls(&calls),
        model_invalid_tool_call("invalid-runtime-call", "read_file", &error),
    ];
    runtime.assert_last_model_message_update(&retry, "append", &expected_messages);
    assert_exact_appended_model_input(&retry, &expected_messages);
}

///
/// *Prepare*: A matching pre-tool hook is configured for filesystem reads.
/// *Do*: The model calls `read_file` with schema-invalid arguments.
/// *Assert*: Validation completes the call as a model-visible failure before Core emits any hook or Runtime tool Action.
///
#[test]
fn invalid_direct_call_does_not_enter_a_matching_pre_tool_hook() {
    // Prepare
    let turn_id = "turn-invalid-hooked-tool";
    let mut harness_config = config();
    harness_config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "observe-file-reads",
        "point": "pre_tool_call",
        "order": 0,
        "selector": {
            "type": "tool_keys",
            "tool_keys": [{
                "target": "filesystem",
                "qualified_name": "file_system.read_file",
            }],
        },
    }]))
    .expect("filesystem hook configuration is valid");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "read through the hook");
    let calls = vec![tool_call(
        "invalid-hooked-call",
        "read_file",
        json!({"path": 7}),
    )];

    // Do
    let error = schema_error("at /path: 7 is not of type \"string\"");
    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "invalid-hooked-call"))
                .observe(tool_execution_finished(
                    turn_id,
                    "invalid-hooked-call",
                    invalid_tool_call_result(&error),
                )),
        )
        .only_action();

    // Assert
    let expected_messages = [
        model_assistant_tool_calls(&calls),
        model_invalid_tool_call("invalid-hooked-call", "read_file", &error),
    ];
    runtime.assert_last_model_message_update(&retry, "append", &expected_messages);
    assert_exact_appended_model_input(&retry, &expected_messages);
}

///
/// *Prepare*: One model completion contains an invalid filesystem call followed by a valid filesystem call.
/// *Do*: Core dispatches only the valid call, checkpoints with both execution states, restores, and accepts the valid result.
/// *Assert*: The restored batch requests the next model completion with both tool results in original call order and commits only the executed result.
///
#[test]
// 导读 · 混合批次必须按调用标识逐项检查。
// 导读 · 别的调用成功执行不能证明这一项也执行过。
fn mixed_valid_and_invalid_batch_dispatches_valid_work_and_preserves_result_order() {
    // Prepare
    let turn_id = "turn-mixed-tool-validation";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "read both files");
    let calls = vec![
        tool_call("invalid-batch-call", "read_file", json!({"path": 7})),
        tool_call(
            "valid-batch-call",
            "read_file",
            json!({"path": "valid.txt"}),
        ),
    ];
    let invalid_error = schema_error("at /path: 7 is not of type \"string\"");
    let valid_action = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(runtime_tool(
                    "file_system.read_file",
                    json!({"path": "valid.txt"}),
                ))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "invalid-batch-call"))
                .observe(tool_execution_started(turn_id, "valid-batch-call"))
                .observe(tool_execution_finished(
                    turn_id,
                    "invalid-batch-call",
                    invalid_tool_call_result(&invalid_error),
                )),
        )
        .only_action();
    runtime.restart_from_checkpoint();
    let valid_result = file_read_success(&valid_action, "valid contents");

    // Do
    let retry = runtime
        .apply(
            valid_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&valid_action, &valid_result, 0),
        )
        .only_action();

    // Assert
    let expected_messages = [
        first_completion["model_input"]["messages"]["messages"][0].clone(),
        model_user_text("read both files"),
        model_assistant_tool_calls(&calls),
        model_invalid_tool_call("invalid-batch-call", "read_file", &invalid_error),
        model_tool_text(
            "valid-batch-call",
            "read_file",
            &valid_result["result"]["structured_content"].to_string(),
        ),
    ];
    runtime.assert_last_model_message_update(&retry, "replace", &expected_messages);
    assert_exact_replaced_model_input(
        &retry,
        &expected_messages,
        &first_completion["model_input"]["tool_catalog"]["tools"],
    );
}
````

</details>

<a id="node-2"></a>

## 2. 区分拒绝、待决和中断

拒绝和等待审批都可能暂时没有工具派发。拒绝已经能给模型一份失败结果，等待则还欠一个决定。排查时要同时查结果与待决动作。

测试 · [`harness/core/src/tests/acceptance_scenarios/permissions/direct.rs`](../../../harness/core/src/tests/acceptance_scenarios/permissions/direct.rs#L1-L416) · 第 1–416 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;

#[test]
// 导读 · 先看允许时会出现什么派发。
// 导读 · 没有正例就很难判断反例到底少了哪一步。
fn allows_direct_tool_call_with_runtime_dispatch() {
    let turn_id = "turn-allowed-direct-tool";
    let mut runtime = runtime_with_read_file_permission_policy("allow", "deny");
    let first_completion = runtime.start_turn(turn_id, "Read this text file.");
    let calls = vec![tool_call(
        "allowed-read",
        "read_file",
        json!({"path": "public.txt"}),
    )];

    runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(runtime_tool(
                    "file_system.read_file",
                    json!({"path": "public.txt"}),
                ))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "allowed-read")),
        )
        .only_action();
}

#[test]
// 导读 · 明确拒绝仍然可以给模型失败反馈。
// 导读 · 与上一节对照，区分原因需要看结果内容。
fn denies_direct_tool_call_with_model_visible_failure_without_runtime_dispatch() {
    let turn_id = "turn-denied-direct-tool";
    let mut runtime = runtime_with_read_file_permission_policy("deny", "allow");
    let first_completion = runtime.start_turn(turn_id, "Read this text file if you can.");
    let calls = vec![tool_call(
        "denied-read",
        "read_file",
        json!({"path": "secrets.txt"}),
    )];
    let failure = permission_denied_failure();

    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "denied-read"))
                .observe(direct_permission_result_committed(
                    turn_id,
                    "denied-read",
                    json!({"path": "secrets.txt"}),
                    failure.clone(),
                ))
                .observe(tool_execution_finished(turn_id, "denied-read", failure)),
        )
        .only_action();

    runtime.assert_last_model_message_update(
        &retry,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_permission_failure("denied-read", "read_file", PERMISSION_DENIED_REASON),
        ],
    );
}

#[test]
// 导读 · 被拒绝后还检查是否跳过执行后钩子。
// 导读 · 若错误地产生后置副作用，仅检查文件值可能发现不了。
fn skips_post_tool_hook_for_denied_direct_tool_call() {
    let turn_id = "turn-denied-direct-tool-with-post-hook";
    let mut config_value = serde_json::to_value(config()).unwrap();
    config_value["capabilities"]["hook_bindings"] = json!([{
        "id": "observe-read-result",
        "point": "post_tool_call",
        "order": 0,
        "selector": {"type": "always"},
    }]);
    config_value["settings"]["tools"]["permissions"] = json!({
        "rules": [{
            "tools": ["file_system.read_file"],
            "decision": "deny",
            "allowlist": [],
            "denylist": [],
            "sensitive": [],
        }],
        "default": "allow",
    });
    let harness_config = serde_json::from_value(config_value).expect("permission policy is valid");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "Read this text file if you can.");
    let calls = vec![tool_call(
        "denied-read-with-post-hook",
        "read_file",
        json!({"path": "secrets.txt"}),
    )];
    let failure = permission_denied_failure();

    let retry = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(
                    turn_id,
                    "denied-read-with-post-hook",
                ))
                .observe(direct_permission_result_committed(
                    turn_id,
                    "denied-read-with-post-hook",
                    json!({"path": "secrets.txt"}),
                    failure.clone(),
                ))
                .observe(tool_execution_finished(
                    turn_id,
                    "denied-read-with-post-hook",
                    failure,
                )),
        )
        .only_action();

    runtime.assert_last_model_message_update(
        &retry,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_permission_failure(
                "denied-read-with-post-hook",
                "read_file",
                PERMISSION_DENIED_REASON,
            ),
        ],
    );
}

#[test]
// 导读 · 待审批时保存的是尚未决定的工作。
// 导读 · 没有立即派发还不代表最终拒绝。
fn keeps_pending_approval_for_direct_tool_call_usable_after_checkpoint_restore() {
    let turn_id = "turn-approval-required-direct-tool";
    let mut runtime = runtime_with_read_file_permission_policy("ask", "allow");
    let first_completion = runtime.start_turn(turn_id, "Read this text file if permitted.");
    let calls = vec![tool_call(
        "approval-required-read",
        "read_file",
        json!({"path": "secrets.txt"}),
    )];

    let approval_action = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id)
                .dispatch(json!({
                    "type": "approval",
                    "call_id": "approval-required-read",
                    "grant_key": "7895770ace3385dbcd849d8e6100fd169aace83163408417bf4d62f95a72bdbb", // gitleaks:allow
                    "tool_id": "file_system.read_file",
                    "display_name": "read_file",
                    "input": {
                        "path": "secrets.txt",
                    },
                }))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, "approval-required-read")),
        )
        .only_action();

    runtime.restart_from_checkpoint();

    runtime
        .apply(
            approve(&approval_action),
            running(turn_id).dispatch(runtime_tool(
                "file_system.read_file",
                json!({"path": "secrets.txt"}),
            )),
        )
        .only_action();
}

#[test]
fn runs_post_tool_hook_after_approved_direct_tool_call_completes() {
    let turn_id = "turn-approve-once-direct-tool";
    let mut config_value = serde_json::to_value(config()).unwrap();
    config_value["capabilities"]["hook_bindings"] = json!([{
        "id": "observe-read-result",
        "point": "post_tool_call",
        "order": 0,
        "selector": {"type": "always"},
    }]);
    config_value["settings"]["tools"]["permissions"] = json!({
        "rules": [{
            "tools": ["file_system.read_file"],
            "decision": "ask",
            "allowlist": [],
            "denylist": [],
            "sensitive": [],
        }],
        "default": "allow",
    });
    let harness_config = serde_json::from_value(config_value).expect("permission policy is valid");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "Read this text file if permitted.");
    let calls = vec![tool_call(
        "approved-read",
        "read_file",
        json!({"path": "secrets.txt"}),
    )];
    let approval_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [expected_approval("approved-read")],
        )
        .only_action();

    let tool_action = runtime
        .apply(
            approve(&approval_action),
            running(turn_id).dispatch(runtime_tool(
                "file_system.read_file",
                json!({"path": "secrets.txt"}),
            )),
        )
        .only_action();
    let tool_result = text_tool_success(&tool_action, "approved file contents");

    runtime
        .apply(
            tool_result.clone(),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["observe-read-result"],
                json!({
                    "tool_call": {
                        "call_id": "approved-read",
                        "call": {
                            "type": "runtime_builtin",
                            "name": "file_system.read_file",
                            "arguments": {"path": "secrets.txt"},
                        },
                    },
                    "tool_result": tool_result["result"],
                }),
            )),
        )
        .only_action();
}

#[test]
// 导读 · 两个看似相同的工具请求也可能属于不同调用。
// 导读 · 核对每份审批对应的身份。
fn resolves_identical_direct_tool_approvals_independently() {
    let turn_id = "turn-parallel-identical-direct-approvals";
    let mut runtime = runtime_with_read_file_permission_policy("ask", "allow");
    let first_completion = runtime.start_turn(turn_id, "Read the same text file twice.");
    let calls = vec![
        tool_call(
            "first-identical-read",
            "read_file",
            json!({"path": "shared.txt"}),
        ),
        tool_call(
            "second-identical-read",
            "read_file",
            json!({"path": "shared.txt"}),
        ),
    ];
    let approval_actions = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [
                expected_approval("first-identical-read"),
                expected_approval("second-identical-read"),
            ],
        )
        .actions();
    let [first_approval_action, second_approval_action]: [Value; 2] = approval_actions
        .try_into()
        .expect("two identical calls require separate approvals");

    assert_eq!(
        first_approval_action["grant_key"],
        second_approval_action["grant_key"]
    );
    assert_ne!(
        action_id(&first_approval_action),
        action_id(&second_approval_action)
    );

    let first_tool = runtime
        .apply(
            approve(&first_approval_action),
            running(turn_id)
                .dispatch(runtime_tool(
                    "file_system.read_file",
                    json!({"path": "shared.txt"}),
                ))
                .keep(&second_approval_action),
        )
        .only_action();

    runtime
        .apply(
            approve(&second_approval_action),
            running(turn_id).keep(&first_tool).dispatch(runtime_tool(
                "file_system.read_file",
                json!({"path": "shared.txt"}),
            )),
        )
        .only_action();
}

#[test]
fn keeps_direct_tool_approval_usable_after_steering() {
    let turn_id = "turn-steered-direct-approval";
    let mut runtime = runtime_with_read_file_permission_policy("ask", "allow");
    let first_completion = runtime.start_turn(turn_id, "Read this text file if permitted.");
    let calls = vec![tool_call(
        "steered-approval-read",
        "read_file",
        json!({"path": "secrets.txt"}),
    )];
    let approval_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [expected_approval("steered-approval-read")],
        )
        .only_action();

    runtime.receive_steering(
        turn_id,
        "Use the contents in the final answer.",
        &[&approval_action],
    );

    runtime
        .apply(
            approve(&approval_action),
            running(turn_id).dispatch(runtime_tool(
                "file_system.read_file",
                json!({"path": "secrets.txt"}),
            )),
        )
        .only_action();
}

#[test]
// 导读 · 中断后检查整批未决项的处理，避免迟到回答使旧动作复活。
fn interrupt_abandons_all_pending_direct_approvals() {
    let turn_id = "turn-interrupted-direct-approvals";
    let reason = "user stopped the turn";
    let mut runtime = runtime_with_read_file_permission_policy("ask", "allow");
    let first_completion = runtime.start_turn(turn_id, "Read both files if permitted.");
    let calls = vec![
        tool_call(
            "first-interrupted-approval",
            "read_file",
            json!({"path": "first.txt"}),
        ),
        tool_call(
            "second-interrupted-approval",
            "read_file",
            json!({"path": "second.txt"}),
        ),
    ];
    let approval_actions = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [
                expected_approval("first-interrupted-approval"),
                expected_approval("second-interrupted-approval"),
            ],
        )
        .actions();
    let [first_approval_action, second_approval_action]: [Value; 2] = approval_actions
        .try_into()
        .expect("two direct approvals are pending");

    runtime.apply(
        json!({
            "type": "interrupt",
            "expected_turn_id": turn_id,
            "reason": reason,
        }),
        interrupted(turn_id, reason)
            .observe(turn_interrupted(turn_id, reason))
            .observe(action_abandoned(
                turn_id,
                &first_approval_action,
                "interrupt",
            ))
            .observe(action_abandoned(
                turn_id,
                &second_approval_action,
                "interrupt",
            )),
    );
}
````

</details>

<a id="node-3"></a>

## 3. 恢复后少一个字段就是损坏吗

检查点省略可推导字段可以减少重复保存，但前提是恢复过程能够把身份精确算回来。测试同时看文档里缺了什么和恢复后得到了什么，这两组断言相互补足。

测试 · [`harness/core/src/core/checkpoint/tests/semantic_tests.rs`](../../../harness/core/src/core/checkpoint/tests/semantic_tests.rs#L1-L308) · 第 1–308 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use serde_json::{Value, json};

use super::cases::*;
use crate::core::checkpoint::{Checkpoint, decode_checkpoint};
use crate::core::pending_input::PendingEntry;
use crate::core::testing::config;
use crate::core::{Message, StoredMessage, TurnState};

#[test]
// 导读 · 先确认序列化布局。
// 导读 · 内存对象和落盘文档允许使用不同表达。
fn checkpoint_serializes_as_a_flat_v1_document() {
    let state = crate::core::initial_state(config()).unwrap();
    let checkpoint = Checkpoint::capture(&state).unwrap();

    let encoded = serde_json::to_value(&checkpoint).unwrap();

    assert_eq!(
        encoded,
        json!({
            "checkpoint_version": 1,
            "compaction_count": 0,
            "context": {
                "messages": []
            },
            "turn": { "type": "idle" },
            "notifications": []
        })
    );
    assert_eq!(decode_checkpoint(&encoded.to_string()).unwrap(), checkpoint);
}

/// *Prepare*: Encode an earlier capture that keeps steering on the Turn and a model-ready notification that recorded no steering before it.
/// *Do*: Decode and restore the checkpoint through the V1 conversion model, then capture it again.
/// *Assert*: The notification comes before the steering in one queue, readiness and identities are kept, and capture writes the queue.
#[test]
// 导读 · 旧版待处理输入和通知需要恢复到同一队列。
// 导读 · 比较顺序比只比较条数更能发现问题。
fn earlier_pending_steering_and_ready_notifications_restore_into_one_queue() {
    // Prepare
    let mut checkpoint = checkpoint_with_turn(json!({
        "type": "active",
        "turn_id": "turn-1",
        "iterations": 1,
        "phase": {
            "type": "awaiting_hook",
            "pending": {
                "hook": "pre_llm_call",
                "hook_binding_ids": ["binding-1"],
                "completion_action_id": test_completion_action_id()
            }
        },
        "queued": { "type": "empty" },
        "pending_steer": [{
            "message": {
                "role": "user",
                "content": [{ "type": "text", "text": "steer after the hook" }]
            },
            "source": "history"
        }],
        "model_input_ready": true
    }));
    checkpoint["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{ "type": "text", "text": "start work" }]
        },
        "source": "history",
        "turn_index": 0
    }]);
    checkpoint["notifications"] = json!([
        {
            "type": "ready",
            "preceding_steers": 0,
            "notification": {
                "id": "notification-ready",
                "source": {
                    "type": "async_tool",
                    "call_id": "call-1",
                    "status": "completed"
                },
                "level": "info",
                "message": "background work completed"
            }
        },
        { "type": "received", "id": "notification-received" }
    ]);

    // Do
    let restored = decode_checkpoint(&checkpoint.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

    // Assert
    let TurnState::Active(active) = &restored.turn else {
        panic!("expected active checkpoint");
    };
    assert!(active.model_input_ready);
    let PendingEntry::Notification(notification) = &restored.pending_input.entries()[0] else {
        panic!("expected notification before steering");
    };
    assert_eq!(notification.id, "notification-ready");
    assert_eq!(
        restored.pending_input.entries()[1],
        PendingEntry::Steering(StoredMessage::visible(Message::user_text(
            "steer after the hook"
        )))
    );
    assert_eq!(restored.pending_input.entries().len(), 2);
    let steering = checkpoint["turn"]["pending_steer"].take();
    checkpoint["turn"]["pending_steer"] = json!([]);
    let notifications = checkpoint["notifications"].as_array_mut().unwrap();
    let ready = notifications.remove(0);
    checkpoint["pending_input"] = json!([
        { "type": "notification", "notification": ready["notification"] },
        { "type": "steering", "message": steering[0] }
    ]);
    assert_eq!(recaptured, checkpoint);
}

/// *Prepare*: Start a Turn, so Core waits for the model and holds no pending input.
/// *Do*: Capture a checkpoint and decode it with the field set of a Core that requires `pending_steer`.
/// *Assert*: Capture writes an empty `pending_steer` and no `pending_input`, so that Core can read it.
#[test]
// 导读 · 兼容性还涉及旧读取者。
// 导读 · 看测试怎样模拟仍然要求旧字段的结构。
fn active_turn_without_pending_input_stays_readable_by_cores_that_require_pending_steer() {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    #[allow(dead_code)]
    struct RequiredPendingSteerCheckpoint {
        checkpoint_version: u8,
        context: Value,
        compaction_count: u64,
        last_reported_context_tokens: Option<u64>,
        estimate_correction: Option<f64>,
        rebuilt_since_reply: Option<bool>,
        turn: RequiredPendingSteerActiveTurn,
        last_finished_turn_id: Option<String>,
        notifications: Value,
    }

    #[derive(serde::Deserialize)]
    #[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
    #[allow(dead_code)]
    enum RequiredPendingSteerActiveTurn {
        Active {
            turn_id: String,
            iterations: u32,
            phase: Value,
            queued: Value,
            pending_steer: Vec<Value>,
            model_input_ready: bool,
            output_limit_retries: Option<u32>,
        },
    }

    // Prepare
    let state = crate::core::testing::started();
    assert!(state.active().is_some());

    // Do
    let encoded = serde_json::to_value(Checkpoint::capture(&state).unwrap()).unwrap();
    let decoded = serde_json::from_value::<RequiredPendingSteerCheckpoint>(encoded.clone());

    // Assert
    assert_eq!(encoded["turn"]["pending_steer"], json!([]));
    assert!(encoded.get("pending_input").is_none());
    let RequiredPendingSteerActiveTurn::Active { pending_steer, .. } = decoded.unwrap().turn;
    assert!(pending_steer.is_empty());
}

/// *Prepare*: An older checkpoint whose context messages carry no Turn index.
/// *Do*: Restore it and capture it again.
/// *Assert*: Each user exchange becomes one Turn, and injected context joins the Turn before it.
#[test]
fn older_checkpoint_messages_restore_into_turn_groups() {
    // Prepare
    let message = |role: &str, text: &str, source: &str| {
        json!({
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
            "source": source
        })
    };
    let mut checkpoint = checkpoint_with_turn(json!({"type": "idle"}));
    checkpoint["context"]["messages"] = json!([
        message("user", "first question", "history"),
        message("assistant", "first answer", "history"),
        message("user", "injected context", "injection"),
        message("user", "second question", "history"),
        message("assistant", "second answer", "history"),
    ]);

    // Do
    let restored = decode_checkpoint(&checkpoint.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

    // Assert
    let indexes = recaptured["context"]["messages"]
        .as_array()
        .unwrap()
        .iter()
        .map(|message| message["turn_index"].clone())
        .collect::<Vec<_>>();
    assert_eq!(
        indexes,
        vec![json!(0), json!(0), json!(0), json!(1), json!(1)]
    );
}

#[test]
// 导读 · 派生身份可以不写入 JSON。
// 导读 · 检查恢复后重建的值是否精确一致，再判断是否丢失。
fn derived_identities_are_absent_from_json_and_reconstructed_exactly() {
    let direct_json = restorable_active_tool_checkpoint();
    let direct_state_json = &direct_json["turn"]["phase"]["batch"]["executions"][0];
    assert!(direct_state_json.get("hook_action_id").is_none());
    assert!(direct_state_json["call"].get("action_id").is_none());
    assert!(direct_state_json["call"].get("call_id").is_none());

    let direct_state = decode_checkpoint(&direct_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &direct_state.turn else {
        panic!("expected active direct-tool checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected direct tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &batch.executions[0].state else {
        panic!("expected pending direct call");
    };
    let crate::core::ExternalCallStage::AwaitingPostHook { hook_action_id, .. } = &pending.stage
    else {
        panic!("expected pending direct post-tool hook");
    };
    let call = &pending.call;
    let direct_action_id = crate::core::tools::external::effect_id_for_operation(
        crate::core::ToolOrigin::TopLevel,
        "call-1",
    );
    assert_eq!(call.call_id, "call-1");
    assert_eq!(call.action_id, direct_action_id);
    assert_eq!(
        hook_action_id,
        &crate::core::hooks::hook_action_id(
            &direct_action_id,
            crate::core::HookPoint::PostToolCall,
        )
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&direct_state).unwrap()).unwrap(),
        direct_json
    );

    let program_json = restorable_pending_program_checkpoint();
    let program_execution_json = &program_json["turn"]["phase"]["batch"]["executions"][0]["execution"]
        ["operations"][0]["execution"];
    assert!(program_execution_json.get("hook_action_id").is_none());
    assert!(program_execution_json["call"].get("action_id").is_none());
    assert!(program_execution_json["call"].get("call_id").is_none());

    let program_state = decode_checkpoint(&program_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &program_state.turn else {
        panic!("expected active program checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected program tool batch");
    };
    let crate::core::ToolExecutionState::ProgramPending { execution } = &batch.executions[0].state
    else {
        panic!("expected pending program execution");
    };
    let capture = execution.capture().unwrap();
    let crate::core::features::programmatic_tool_calling::ProgramOperationRecord::ExternalPending {
        id,
        pending,
        ..
    } = &capture.operations()[0]
    else {
        panic!("expected pending external program operation");
    };
    let program_action_id = crate::core::tools::external::effect_id_for_operation(
        crate::core::ToolOrigin::Programmatic,
        "operation-1",
    );
    assert_eq!(id, "operation-1");
    let crate::core::ExternalCallStage::AwaitingPreHook { hook_action_id, .. } =
        &pending.external.stage
    else {
        panic!("expected pending program pre-tool hook");
    };
    let call = &pending.external.call;
    assert_eq!(call.call_id, "operation-1");
    assert_eq!(call.action_id, program_action_id);
    assert_eq!(
        hook_action_id,
        &crate::core::hooks::hook_action_id(
            &program_action_id,
            crate::core::HookPoint::PreToolCall,
        )
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&program_state).unwrap()).unwrap(),
        program_json
    );
}
````

</details>

<a id="node-4"></a>

## 4. 看得到历史，为什么继续不了

遇到只读会话时，先检查列表里选中的会话 ID，再检查继续命令实际返回的 ID。两者不同可能是继续操作跳过了无法写入的记录，不能据此认为最近一次对话被清空。

测试 · [`tests/app_server/test_session_log_read_only.py`](../../../tests/app_server/test_session_log_read_only.py#L35-L274) · 第 35–274 行

<details>
<summary>展开带中文注释的源码</summary>

````python
def _log_record(record_type: str, sequence: int, payload: Any) -> bytes:
    header: dict[str, Any] = {
        "recovery_journal_record_version": 1,
        "sequence": sequence,
        "type": record_type,
        "previous_record_sha256": None,
    }
    payload_bytes = canonical_json(payload)
    header["record_sha256"] = hashlib.sha256(
        _journal_record_bytes(payload_bytes, header)
    ).hexdigest()
    return _journal_record_bytes(payload_bytes, header) + b"\n"


# 导读 · 先看测试怎样制造只能当日志读取的会话。
# 导读 · 不要在真实会话目录里手工改版本来复现。
def _convert_to_log(session_root: Path, session_id: str) -> None:
    """Rewrite a generation store as the log a newer build writes, as the
    harness tests' ``convert_to_log`` does.
    """
    current = json.loads((session_root / "CURRENT").read_bytes())
    generation_dir = session_root / "generations" / current["generation"]
    manifest = json.loads((generation_dir / "manifest.json").read_bytes())
    snapshot_sequence = manifest["snapshot_sequence"]
    assert snapshot_sequence >= 2, manifest
    documents_dir = session_root / "documents"
    documents_dir.mkdir(exist_ok=True)

    def document(descriptor: dict[str, Any]) -> dict[str, Any]:
        name = f"{descriptor['sha256']}.json"
        shutil.copyfile(generation_dir / descriptor["path"], documents_dir / name)
        return {**descriptor, "path": name}

    log_id = uuid.uuid4().hex
    header_sequence = snapshot_sequence - 1
    lines = [
        _log_record(
            "log_header",
            header_sequence,
            {
                "log_id": log_id,
                "session_id": session_id,
                "created_at": manifest["created_at"],
            },
        ),
        _log_record(
            "checkpoint",
            snapshot_sequence,
            {
                "kind": "import",
                "created_at": manifest["created_at"],
                "execution_state": manifest["execution_state"],
                "checkpoint": document(manifest["checkpoint"]),
                "runtime_state": document(manifest["runtime_state"]),
                "projection_state": document(manifest["projection_state"]),
            },
        ),
    ]
    journal = session_root / manifest["recovery_journal_segment"]["path"]
    for raw in journal.read_bytes().splitlines():
        record = json.loads(raw)
        lines.append(_log_record(record["type"], record["sequence"], record["payload"]))
    logs = session_root / LOGS_DIRNAME
    logs.mkdir()
    (logs / log_file_name(header_sequence, log_id)).write_bytes(b"".join(lines))
    (session_root / "CURRENT").write_bytes(
        canonical_json({
            "store_format": STORE_FORMAT,
            "store_format_minor": _LOG_LAYOUT_MINOR,
            "session_id": session_id,
            "layout": "log",
        })
        + b"\n"
    )
    shutil.rmtree(session_root / "generations")
    shutil.rmtree(session_root / "journal")


def _session_root(storage: Path, session_id: str) -> Path:
    (root,) = [
        path for path in storage.rglob(session_id) if path.parent.name == "unified"
    ]
    return root


async def _logged_and_plain_sessions(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    log_newest: bool = False,
) -> tuple[str, str]:
    """Two sessions with a finished turn each, the first (or with
    ``log_newest`` the second) rewritten as a log once their app server stopped.
    """
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    session_ids: list[str] = []
    for channel in ("1", "2"):
        await first.open(channel, **DESKTOP)
        session_id = await first.start(channel, tmp_path)
        await first.turn(channel, session_id, "say hi")
        await _read_once_idle(first, session_id, channel=channel)
        session_ids.append(session_id)
    await first.close()
    logged, plain = reversed(session_ids) if log_newest else session_ids
    _convert_to_log(_session_root(tmp_path / "logs", logged), logged)
    return logged, plain


@pytest.mark.asyncio
# 导读 · 列表与读取仍然可用。
# 导读 · 把能查看与能继续分别记成两列。
async def test_a_session_kept_as_a_log_is_listed_and_read_as_read_only(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with a finished turn that a newer build rewrote as a
        log, and a plain one.
    *Do*: List the sessions and read the log one from a new app server.
    *Assert*: The log session is marked read-only for a newer writer and still
        shows its history; the plain one carries no read-only reason.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    listed = await second.rpc("1", "session/list", {})
    read = await second.rpc("1", "session/read", {"sessionId": logged})
    await second.close()

    # Assert
    rows = {item["id"]: item for item in listed["items"]}
    assert rows[logged]["readOnlyReason"] == "store_requires_newer_writer"
    assert "readOnlyReason" not in rows[plain]
    session = read["state"]["session"]
    assert session["readOnlyReason"] == "store_requires_newer_writer"
    assert read["state"]["history"]


@pytest.mark.asyncio
# 导读 · 找冲突码和需要更新写入端的具体标识。
# 导读 · 这条证据指向存储兼容性，和编辑工具授权无关。
async def test_resuming_a_session_kept_as_a_log_is_a_conflict_naming_the_newer_writer(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with a finished turn that a newer build rewrote as a
        log, and a plain one.
    *Do*: Resume each from a new app server.
    *Assert*: The log session is refused as a conflict naming the newer writer;
        the plain one resumes with no read-only reason.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)
    await second.open("2", **DESKTOP)

    # Do
    refused = await second.request("1", "session/resume", {"sessionId": logged})
    resumed = await second.rpc("2", "session/resume", {"sessionId": plain})
    await second.close()

    # Assert
    assert refused["error"]["code"] == ProtocolErrorCode.CONFLICT.value, refused
    assert refused["error"]["data"]["harnessCode"] == "store_requires_newer_writer"
    assert "readOnlyReason" not in resumed["state"]["session"]


@pytest.mark.asyncio
# 导读 · 检查哪些会话需要当前服务器响应。
# 导读 · 可见历史不一定有可执行的待办。
async def test_a_session_kept_as_a_log_owes_no_reply_this_server_could_send(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A log session and a plain one, each owing a reply.
    *Do*: List the sessions that owe a reply.
    *Assert*: Only the plain one is listed: this server cannot resume the log
        session to send its reply.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    for session_id in (logged, plain):
        meta_path = _session_root(tmp_path / "logs", session_id) / "meta.json"
        meta = json.loads(meta_path.read_text())
        meta["owed_replies"] = [{"to_session_id": "starter", "turn_id": "t1"}]
        meta_path.write_text(json.dumps(meta))
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    listed = await second.rpc("1", "session/list", {"owesReply": True})
    await second.close()

    # Assert
    assert [item["id"] for item in listed["items"]] == [plain]


@pytest.mark.asyncio
# 导读 · 最近的一条记录可能被跳过。
# 导读 · 继续后对照返回的会话 ID，防止拿另一段历史解释当前文件。
async def test_continue_skips_a_newer_session_kept_as_a_log(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Two sessions, the newer one rewritten as a log by a newer
        build.
    *Do*: Continue the latest session from a new app server.
    *Assert*: It continues the older plain session, which this server can
        resume, instead of failing on the log one.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services, log_newest=True
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    listed = await second.rpc("1", "session/list", {})
    assert [item["id"] for item in listed["items"]] == [logged, plain]

    # Do
    continued = await second.request(
        "1", "session/continue", {"agentConfig": {"cwd": str(tmp_path)}}
    )
    await second.close()

    # Assert
    assert "error" not in continued, continued
    assert continued["result"]["state"]["session"]["id"] == plain
````

</details>

## 回到案例

把参数换成满足约束的值，其他条件保持不变。若仍然没有派发但出现权限拒绝，说明已经走得更远。继续修参数只会浪费时间。

[回到第 14 章](../14-troubleshooting.md)
