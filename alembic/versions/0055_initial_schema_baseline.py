"""0055 · 单一初始建表基线（迁移合一，D02-11）。

本文件取代 ``0001_initial_schema`` … ``0055_add_agent_message_history_public_index``
共 55 个历史脚本，内容为「55 个脚本顺序执行后的最终 schema」的净 DDL：
  68 张表（含 4 张非 ORM 的 step_persistence_conv_* 会话表）、索引、CHECK /
  UNIQUE / PRIMARY KEY / 延迟循环外键、序列；不含 alembic_version（由 Alembic 自管）。

生成依据：临时 PostgreSQL 实例跑完 55 脚本后 ``pg_dump --schema-only``；
等价性由「单基线库 vs 55 脚本库」的 dump diff 为空证明（见 PR 说明）。
**本文件为冻结基线，勿手改**：schema 变更一律新增后续 revision。
"""

from alembic import op

revision = "0055"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the complete schema in pg_dump dependency order."""
    op.execute(
        """
        CREATE TABLE public.agent_artifact (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            artifact_id text NOT NULL,
            artifact_version bigint NOT NULL,
            session_id text NOT NULL,
            execution_id text NOT NULL,
            round_id text NOT NULL,
            artifact_kind text NOT NULL,
            input_revision bigint NOT NULL,
            actual_input_digest character(64) NOT NULL,
            actual_model_ref text NOT NULL,
            summary text,
            body_text text,
            body_ref text,
            result_payload jsonb,
            result_digest character(64) NOT NULL,
            source_available_state text NOT NULL,
            published_at timestamp with time zone,
            cleaned_at timestamp with time zone,
            CONSTRAINT ck_agent_artifact_body_exclusive CHECK (((body_text IS NULL) OR (body_ref IS NULL))),
            CONSTRAINT ck_agent_artifact_input_revision CHECK ((input_revision >= 1)),
            CONSTRAINT ck_agent_artifact_kind CHECK ((artifact_kind = ANY (ARRAY['plan'::text, 'explanation'::text, 'comparison'::text, 'candidate'::text, 'news'::text, 'backtest'::text, 'period'::text, 'stock_final'::text]))),
            CONSTRAINT ck_agent_artifact_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_artifact_schema_version CHECK ((schema_version = 1)),
            CONSTRAINT ck_agent_artifact_version CHECK ((artifact_version >= 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_asset_version (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            asset_id text NOT NULL,
            asset_version text NOT NULL,
            asset_kind text NOT NULL,
            display_name text NOT NULL,
            digest character(64) NOT NULL,
            origin_ref text,
            metadata_payload jsonb,
            body_text text,
            body_ref text,
            read_state text NOT NULL,
            verification_state text NOT NULL,
            available_at timestamp with time zone,
            disabled_at timestamp with time zone,
            cleaned_at timestamp with time zone,
            disabled_revision bigint DEFAULT 0 NOT NULL,
            tombstoned boolean DEFAULT false NOT NULL,
            CONSTRAINT ck_agent_asset_version_body_exclusive CHECK (((body_text IS NULL) OR (body_ref IS NULL))),
            CONSTRAINT ck_agent_asset_version_disabled_revision CHECK ((disabled_revision >= 0)),
            CONSTRAINT ck_agent_asset_version_kind CHECK ((asset_kind = ANY (ARRAY['source'::text, 'skill'::text, 'role'::text, 'prompt'::text, 'mcp_schema'::text, 'plan'::text, 'comparison_manifest'::text, 'summary'::text]))),
            CONSTRAINT ck_agent_asset_version_read_state CHECK ((read_state = ANY (ARRAY['unread'::text, 'ready'::text, 'partial'::text, 'unavailable'::text, 'disabled'::text, 'unknown'::text]))),
            CONSTRAINT ck_agent_asset_version_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_asset_version_schema_version CHECK ((schema_version = 1)),
            CONSTRAINT ck_agent_asset_version_verification_state CHECK ((verification_state = ANY (ARRAY['program_verified'::text, 'partial_verified'::text, 'human_verified'::text, 'unverified'::text, 'unknown'::text, 'source_unavailable'::text])))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_body_payload (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            body_ref text NOT NULL,
            owner_kind text NOT NULL,
            owner_id text NOT NULL,
            owner_version text NOT NULL,
            message_id text,
            artifact_id text,
            artifact_version bigint,
            asset_id text,
            asset_version text,
            encoding text NOT NULL,
            block_ordinal smallint DEFAULT 0 NOT NULL,
            payload_bytes bytea NOT NULL,
            byte_length bigint NOT NULL,
            payload_digest character(64) NOT NULL,
            CONSTRAINT ck_agent_body_payload_artifact_pair CHECK (((artifact_id IS NULL) = (artifact_version IS NULL))),
            CONSTRAINT ck_agent_body_payload_asset_pair CHECK (((asset_id IS NULL) = (asset_version IS NULL))),
            CONSTRAINT ck_agent_body_payload_block_ordinal CHECK ((block_ordinal = 0)),
            CONSTRAINT ck_agent_body_payload_byte_length_exact CHECK ((byte_length = octet_length(payload_bytes))),
            CONSTRAINT ck_agent_body_payload_byte_length_nonneg CHECK ((byte_length >= 0)),
            CONSTRAINT ck_agent_body_payload_encoding CHECK ((encoding = 'utf-8'::text)),
            CONSTRAINT ck_agent_body_payload_owner_exclusive CHECK ((((owner_kind = 'message'::text) AND (message_id IS NOT NULL) AND (artifact_id IS NULL) AND (asset_id IS NULL)) OR ((owner_kind = 'artifact'::text) AND (message_id IS NULL) AND (artifact_id IS NOT NULL) AND (asset_id IS NULL)) OR ((owner_kind = 'asset'::text) AND (message_id IS NULL) AND (artifact_id IS NULL) AND (asset_id IS NOT NULL)))),
            CONSTRAINT ck_agent_body_payload_owner_kind CHECK ((owner_kind = ANY (ARRAY['message'::text, 'artifact'::text, 'asset'::text]))),
            CONSTRAINT ck_agent_body_payload_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_body_payload_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_cleanup_job (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            cleanup_job_id text NOT NULL,
            owner_ref text NOT NULL,
            preview_digest character(64) NOT NULL,
            expected_revision bigint NOT NULL,
            exact_identity_set jsonb NOT NULL,
            content_manifest jsonb,
            phase text NOT NULL,
            complete boolean DEFAULT false NOT NULL,
            fence_committed boolean DEFAULT false NOT NULL,
            verified_counts jsonb,
            error_category text,
            sqlstate text,
            verified_at timestamp with time zone,
            CONSTRAINT ck_agent_cleanup_job_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_cleanup_job_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_command (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            command_record_id text NOT NULL,
            client_command_id text NOT NULL,
            target_id text NOT NULL,
            command_kind text NOT NULL,
            session_id text,
            execution_id text,
            round_id text,
            expected_revision bigint NOT NULL,
            input_revision bigint,
            input_digest character(64) NOT NULL,
            request_payload jsonb,
            commit_state text NOT NULL,
            delivery_state text NOT NULL,
            consumption_state text NOT NULL,
            receipt_payload jsonb,
            error_code text,
            native_destination_ref text,
            idempotency_key text,
            consumed_at timestamp with time zone,
            verified_at timestamp with time zone,
            transfer_id text,
            transfer_phase text,
            sendable_owner text,
            transfer_source_kind text,
            transfer_source_id text,
            transfer_source_revision bigint,
            transfer_source_claimed boolean DEFAULT false NOT NULL,
            CONSTRAINT ck_agent_command_commit_state CHECK ((commit_state = ANY (ARRAY['committed'::text, 'not_committed'::text, 'commit_unknown'::text]))),
            CONSTRAINT ck_agent_command_input_revision CHECK (((input_revision IS NULL) OR (input_revision >= 1))),
            CONSTRAINT ck_agent_command_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_command_schema_version CHECK ((schema_version = 1)),
            CONSTRAINT ck_agent_command_sendable_owner CHECK (((sendable_owner IS NULL) OR (sendable_owner = ANY (ARRAY['source'::text, 'target'::text, 'none'::text])))),
            CONSTRAINT ck_agent_command_transfer_phase CHECK (((transfer_phase IS NULL) OR (transfer_phase = ANY (ARRAY['prepared'::text, 'target_installed'::text, 'completed'::text, 'conflict'::text, 'not_committed'::text, 'unknown'::text]))))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_decision (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            decision_id text NOT NULL,
            session_id text NOT NULL,
            execution_id text NOT NULL,
            round_id text,
            node_id text,
            decision_kind text NOT NULL,
            tool_call_id text,
            question_payload jsonb,
            answer_schema jsonb,
            parameter_digest character(64),
            source_scope_digest character(64),
            service_ref text,
            tool_ref text,
            tool_schema_version text,
            expires_at timestamp with time zone,
            answer_consumed_at timestamp with time zone,
            answer_command_id text,
            grant_id text,
            grant_revision bigint,
            grant_state text,
            dispatch_operation_id text,
            presentation_batch_seq bigint NOT NULL,
            data_consent_payload jsonb,
            CONSTRAINT ck_agent_decision_clarification_round_required CHECK (((decision_kind = 'user_choice'::text) OR ((round_id IS NOT NULL) AND (node_id IS NOT NULL)))),
            CONSTRAINT ck_agent_decision_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_decision_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_execution (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            execution_id text NOT NULL,
            session_id text NOT NULL,
            execution_kind text NOT NULL,
            source_module text,
            business_request_id text,
            intent_digest character(64),
            parent_execution_id text,
            node_id text NOT NULL,
            comparison_group_ref text,
            comparison_lane_ref text,
            current_round_id text,
            display_state text NOT NULL,
            goal_coverage text NOT NULL,
            owner_epoch bigint DEFAULT 1 NOT NULL,
            dispatch_closed boolean DEFAULT false NOT NULL,
            deletion_fenced boolean DEFAULT false NOT NULL,
            model_attempt_count bigint DEFAULT 0 NOT NULL,
            tool_call_count bigint DEFAULT 0 NOT NULL,
            active_ms bigint DEFAULT 0 NOT NULL,
            event_seq bigint DEFAULT 0 NOT NULL,
            last_verified_at timestamp with time zone,
            ended_at timestamp with time zone,
            unknown_refs jsonb,
            CONSTRAINT ck_agent_execution_counters_nonneg CHECK (((model_attempt_count >= 0) AND (tool_call_count >= 0) AND (active_ms >= 0))),
            CONSTRAINT ck_agent_execution_display_state CHECK ((display_state = ANY (ARRAY['queued'::text, 'running'::text, 'waiting_dependency'::text, 'waiting_user'::text, 'pausing'::text, 'paused'::text, 'ending'::text, 'unknown'::text, 'ended'::text, 'failed'::text, 'complete'::text, 'partial'::text, 'planned'::text, 'withdrawn'::text, 'closed_unknown'::text]))),
            CONSTRAINT ck_agent_execution_event_seq CHECK ((event_seq >= 0)),
            CONSTRAINT ck_agent_execution_goal_coverage CHECK ((goal_coverage = ANY (ARRAY['full'::text, 'partial'::text, 'none'::text, 'unknown'::text]))),
            CONSTRAINT ck_agent_execution_intent_keys CHECK ((((execution_kind = 'leaf'::text) AND (source_module IS NULL) AND (business_request_id IS NULL)) OR ((execution_kind = ANY (ARRAY['root'::text, 'comparison_lane'::text])) AND (source_module IS NOT NULL) AND (business_request_id IS NOT NULL)))),
            CONSTRAINT ck_agent_execution_kind CHECK ((execution_kind = ANY (ARRAY['root'::text, 'leaf'::text, 'comparison_lane'::text]))),
            CONSTRAINT ck_agent_execution_no_self_parent CHECK (((parent_execution_id IS NULL) OR (parent_execution_id <> execution_id))),
            CONSTRAINT ck_agent_execution_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_execution_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_message (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            message_id text NOT NULL,
            session_id text NOT NULL,
            execution_id text,
            round_id text,
            node_id text,
            event_id text NOT NULL,
            session_seq bigint NOT NULL,
            execution_seq bigint,
            event_kind text NOT NULL,
            payload_kind text NOT NULL,
            subject_id text NOT NULL,
            subject_revision bigint NOT NULL,
            role text,
            role_id text,
            role_version text,
            body_text text,
            body_ref text,
            payload jsonb,
            input_revision bigint,
            occurred_at timestamp with time zone NOT NULL,
            committed_at timestamp with time zone NOT NULL,
            native_fact_ref text,
            tool_call_id text,
            search_text text,
            model_text text,
            body_untrusted boolean,
            CONSTRAINT ck_agent_message_body_exclusive CHECK (((body_text IS NULL) OR (body_ref IS NULL))),
            CONSTRAINT ck_agent_message_event_kind CHECK ((event_kind = ANY (ARRAY['session_changed'::text, 'draft_saved'::text, 'execution_accepted'::text, 'input_bound'::text, 'execution_changed'::text, 'node_changed'::text, 'public_message_saved'::text, 'source_read_saved'::text, 'source_disabled'::text, 'tool_call_recorded'::text, 'tool_result_saved'::text, 'decision_required'::text, 'command_changed'::text, 'artifact_saved'::text, 'usage_changed'::text, 'read_mark_saved'::text, 'cleanup_changed'::text]))),
            CONSTRAINT ck_agent_message_execution_round_pair CHECK ((((execution_id IS NULL) AND (round_id IS NULL)) OR ((execution_id IS NOT NULL) AND (round_id IS NOT NULL)))),
            CONSTRAINT ck_agent_message_execution_seq_pair CHECK (((execution_id IS NULL) = (execution_seq IS NULL))),
            CONSTRAINT ck_agent_message_input_revision CHECK (((input_revision IS NULL) OR (input_revision >= 1))),
            CONSTRAINT ck_agent_message_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_message_role CHECK (((role IS NULL) OR (role = ANY (ARRAY['user'::text, 'assistant'::text, 'tool'::text, 'public_status'::text])))),
            CONSTRAINT ck_agent_message_schema_version CHECK ((schema_version = 1)),
            CONSTRAINT ck_agent_message_session_seq_nonneg CHECK ((session_seq >= 0)),
            CONSTRAINT ck_agent_message_subject_revision CHECK ((subject_revision >= 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_operation (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            operation_id text NOT NULL,
            session_id text,
            execution_id text,
            round_id text,
            workflow_id text,
            step_id text,
            call_kind text,
            ordinal bigint,
            sdk_run_id text,
            model_call_id text,
            tool_call_id text,
            invocation_id text,
            attempt_refs jsonb,
            owner_epoch bigint NOT NULL,
            run_epoch bigint NOT NULL,
            phase text NOT NULL,
            effect_state text NOT NULL,
            io_state text NOT NULL,
            grant_id text,
            grant_revision bigint,
            parameter_digest character(64),
            request_ref text,
            result_ref text,
            result_payload jsonb,
            worker_refs jsonb,
            deadline_at timestamp with time zone,
            dispatched_at timestamp with time zone,
            exited_at timestamp with time zone,
            verified_at timestamp with time zone,
            active_ms bigint DEFAULT 0 NOT NULL,
            elapsed_ms bigint DEFAULT 0 NOT NULL,
            error_code text,
            error_category text,
            delivery_manifest jsonb,
            artifact_id text,
            artifact_version bigint,
            data_consent_claims jsonb,
            CONSTRAINT ck_agent_operation_artifact_pair CHECK (((artifact_id IS NULL) = (artifact_version IS NULL))),
            CONSTRAINT ck_agent_operation_effect_state CHECK ((effect_state = ANY (ARRAY['not_dispatched'::text, 'dispatched'::text, 'confirmed'::text, 'unknown'::text]))),
            CONSTRAINT ck_agent_operation_elapsed_nonneg CHECK (((active_ms >= 0) AND (elapsed_ms >= 0))),
            CONSTRAINT ck_agent_operation_phase CHECK ((phase = ANY (ARRAY['prepared'::text, 'dispatch_claimed'::text, 'dispatched'::text, 'result_saved'::text, 'failed_confirmed'::text, 'unknown'::text]))),
            CONSTRAINT ck_agent_operation_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_operation_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_read_mark (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            marker_id text NOT NULL,
            marker_kind text NOT NULL,
            target_id text NOT NULL,
            session_id text,
            last_seq bigint DEFAULT 0 NOT NULL,
            batch_seq bigint DEFAULT 0 NOT NULL,
            postponed_through_seq bigint DEFAULT 0 NOT NULL,
            read_targets jsonb,
            CONSTRAINT ck_agent_read_mark_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_read_mark_schema_version CHECK ((schema_version = 1)),
            CONSTRAINT ck_agent_read_mark_waternarks_nonneg CHECK (((last_seq >= 0) AND (batch_seq >= 0) AND (postponed_through_seq >= 0)))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_resource_slot (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            slot_id text NOT NULL,
            slot_kind text NOT NULL,
            execution_id text,
            node_id text,
            round_id text,
            owner_epoch bigint DEFAULT 0 NOT NULL,
            run_epoch bigint DEFAULT 0 NOT NULL,
            claimed_at timestamp with time zone,
            released_at timestamp with time zone,
            release_verified boolean DEFAULT false NOT NULL,
            operation_refs jsonb,
            CONSTRAINT ck_agent_resource_slot_guard_unassigned CHECK (((slot_kind = 'global_guard'::text) = (execution_id IS NULL))),
            CONSTRAINT ck_agent_resource_slot_kind CHECK ((slot_kind = ANY (ARRAY['total'::text, 'leaf'::text, 'global_guard'::text]))),
            CONSTRAINT ck_agent_resource_slot_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_resource_slot_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_round (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            round_id text NOT NULL,
            execution_id text NOT NULL,
            round_number bigint NOT NULL,
            workflow_id text NOT NULL,
            workflow_code_version text NOT NULL,
            run_epoch bigint NOT NULL,
            previous_round_id text,
            input_revision bigint NOT NULL,
            plan_revision bigint NOT NULL,
            frozen_manifest jsonb,
            actual_input jsonb,
            frozen_digest character(64),
            actual_digest character(64),
            plan_asset_id text,
            plan_asset_version text,
            model_binding jsonb,
            native_state text,
            stop_reason text,
            goal_coverage text DEFAULT 'unknown'::text NOT NULL,
            final_saved boolean DEFAULT false NOT NULL,
            convergence_confirmed boolean DEFAULT false NOT NULL,
            active_round boolean DEFAULT false NOT NULL,
            last_verified_at timestamp with time zone,
            ended_at timestamp with time zone,
            sdk_history_ref text,
            CONSTRAINT ck_agent_round_goal_coverage CHECK ((goal_coverage = ANY (ARRAY['full'::text, 'partial'::text, 'none'::text, 'unknown'::text]))),
            CONSTRAINT ck_agent_round_no_self_previous CHECK (((previous_round_id IS NULL) OR (previous_round_id <> round_id))),
            CONSTRAINT ck_agent_round_number CHECK ((round_number >= 1)),
            CONSTRAINT ck_agent_round_plan_asset_pair CHECK (((plan_asset_id IS NULL) = (plan_asset_version IS NULL))),
            CONSTRAINT ck_agent_round_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_round_revisions CHECK (((input_revision >= 1) AND (plan_revision >= 1))),
            CONSTRAINT ck_agent_round_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_session (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            session_id text NOT NULL,
            title text NOT NULL,
            title_user_set boolean DEFAULT false NOT NULL,
            pinned boolean DEFAULT false NOT NULL,
            archived boolean DEFAULT false NOT NULL,
            draft_revision bigint DEFAULT 1 NOT NULL,
            draft_payload jsonb,
            draft_transfer_ref text,
            causal_head_ref text,
            source_module text,
            origin_ref text,
            parent_session_id text,
            branch_metadata jsonb,
            event_seq bigint DEFAULT 0 NOT NULL,
            cleaned_at timestamp with time zone,
            CONSTRAINT ck_agent_session_draft_revision CHECK ((draft_revision >= 1)),
            CONSTRAINT ck_agent_session_event_seq CHECK ((event_seq >= 0)),
            CONSTRAINT ck_agent_session_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_session_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.agent_source_link (
            user_scope text NOT NULL,
            schema_version smallint DEFAULT 1 NOT NULL,
            created_at timestamp with time zone DEFAULT now() NOT NULL,
            updated_at timestamp with time zone DEFAULT now() NOT NULL,
            revision bigint DEFAULT 1 NOT NULL,
            link_id text NOT NULL,
            source_id text NOT NULL,
            source_version text NOT NULL,
            consumer_kind text NOT NULL,
            consumer_id text NOT NULL,
            consumer_version text NOT NULL,
            session_id text,
            execution_id text,
            round_id text,
            message_id text,
            artifact_id text,
            artifact_version bigint,
            derived_asset_id text,
            derived_asset_version text,
            locator_payload jsonb,
            claim_ref text,
            relation_kind text NOT NULL,
            disabled_inherited boolean DEFAULT false NOT NULL,
            CONSTRAINT ck_agent_source_link_artifact_pair CHECK (((artifact_id IS NULL) = (artifact_version IS NULL))),
            CONSTRAINT ck_agent_source_link_consumer_kind CHECK ((consumer_kind = ANY (ARRAY['draft'::text, 'execution'::text, 'round'::text, 'message'::text, 'artifact'::text, 'asset'::text]))),
            CONSTRAINT ck_agent_source_link_consumer_null_combination CHECK ((((consumer_kind = 'draft'::text) AND (session_id IS NOT NULL) AND (execution_id IS NULL) AND (round_id IS NULL) AND (message_id IS NULL) AND (artifact_id IS NULL) AND (derived_asset_id IS NULL)) OR ((consumer_kind = 'execution'::text) AND (session_id IS NULL) AND (execution_id IS NOT NULL) AND (round_id IS NULL) AND (message_id IS NULL) AND (artifact_id IS NULL) AND (derived_asset_id IS NULL)) OR ((consumer_kind = 'round'::text) AND (session_id IS NULL) AND (execution_id IS NULL) AND (round_id IS NOT NULL) AND (message_id IS NULL) AND (artifact_id IS NULL) AND (derived_asset_id IS NULL)) OR ((consumer_kind = 'message'::text) AND (session_id IS NULL) AND (execution_id IS NULL) AND (round_id IS NULL) AND (message_id IS NOT NULL) AND (artifact_id IS NULL) AND (derived_asset_id IS NULL)) OR ((consumer_kind = 'artifact'::text) AND (session_id IS NULL) AND (execution_id IS NULL) AND (round_id IS NULL) AND (message_id IS NULL) AND (artifact_id IS NOT NULL) AND (artifact_version IS NOT NULL) AND (derived_asset_id IS NULL)) OR ((consumer_kind = 'asset'::text) AND (session_id IS NULL) AND (execution_id IS NULL) AND (round_id IS NULL) AND (message_id IS NULL) AND (artifact_id IS NULL) AND (derived_asset_id IS NOT NULL) AND (derived_asset_version IS NOT NULL)))),
            CONSTRAINT ck_agent_source_link_revision CHECK ((revision >= 1)),
            CONSTRAINT ck_agent_source_link_schema_version CHECK ((schema_version = 1))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.ai_attempt (
            attempt_id character varying NOT NULL,
            invocation_id character varying NOT NULL,
            task_id character varying NOT NULL,
            candidate_index integer NOT NULL,
            retry_index integer NOT NULL,
            connection_id character varying NOT NULL,
            connection_revision integer NOT NULL,
            adapter_kind character varying NOT NULL,
            configured_model character varying NOT NULL,
            actual_model character varying,
            security_revision integer NOT NULL,
            reservation_id character varying,
            status character varying NOT NULL,
            error_code character varying,
            duration_ms double precision,
            input_total_tokens integer,
            uncached_input_tokens integer,
            cache_read_tokens integer,
            cache_write_tokens integer,
            output_tokens integer,
            encoder_input_tokens integer,
            text_count integer,
            usage_status character varying DEFAULT 'unavailable'::character varying NOT NULL,
            usage_revision integer DEFAULT 0 NOT NULL,
            accounted_usage_revision integer DEFAULT 0 NOT NULL,
            usage_fingerprint character varying,
            usage_window_expires_at timestamp without time zone,
            usage_window_closed_at timestamp without time zone,
            cost_cny numeric(24,8),
            created_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL,
            updated_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.ai_invocation (
            invocation_id character varying NOT NULL,
            scenario_id character varying NOT NULL,
            trigger character varying NOT NULL,
            run_id character varying,
            budget_policy_snapshot jsonb,
            reservations jsonb DEFAULT '[]'::jsonb NOT NULL,
            candidate_decisions jsonb DEFAULT '[]'::jsonb,
            owner_session_id character varying NOT NULL,
            owner_epoch integer NOT NULL,
            owner_lease_expires_at timestamp without time zone NOT NULL,
            test_operation_id character varying,
            draft_fingerprint character varying,
            created_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL,
            updated_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.ai_usage_monthly (
            month character varying(6) NOT NULL,
            aggregation_scope character varying(16) NOT NULL,
            grouping_key character varying NOT NULL,
            scenario_id character varying,
            trigger character varying,
            task_id character varying,
            connection_id character varying,
            invocation_count integer DEFAULT 0 NOT NULL,
            attempt_count integer DEFAULT 0 NOT NULL,
            succeeded_count integer DEFAULT 0 NOT NULL,
            cost_cny numeric(24,8) DEFAULT 0 NOT NULL,
            last_usage_revision integer DEFAULT 0 NOT NULL,
            created_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL,
            updated_at timestamp without time zone DEFAULT (now() AT TIME ZONE 'UTC'::text) NOT NULL
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.app_state (
            config_key character varying NOT NULL,
            config_value character varying NOT NULL,
            updated_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.backtest_results (
            id bigint NOT NULL,
            run_id character varying(16) NOT NULL,
            strategy_name character varying NOT NULL,
            params_snapshot jsonb,
            start_date date NOT NULL,
            end_date date NOT NULL,
            initial_capital numeric(20,4),
            total_return numeric(12,6),
            annualized_return numeric(12,6),
            sharpe_ratio numeric(12,6),
            max_drawdown numeric(12,6),
            calmar_ratio numeric(12,6),
            ic_mean numeric(12,6),
            ic_ir numeric(12,6),
            win_rate numeric(8,4),
            profit_factor numeric(12,6),
            total_trades integer,
            volatility numeric(12,6),
            information_ratio numeric(12,6),
            tracking_error numeric(12,6),
            nav_curve_json jsonb,
            trades_json jsonb,
            period_stats_json jsonb,
            execution_price character varying(20),
            allow_limit_up_buy boolean,
            allow_limit_down_sell boolean,
            slippage_model character varying(20),
            app_version character varying(32),
            executed_at timestamp without time zone DEFAULT now(),
            duration_ms integer,
            quality_json jsonb,
            config_json jsonb,
            executed_at_utc timestamp with time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE SEQUENCE public.backtest_results_id_seq
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )
    op.execute(
        """
        ALTER SEQUENCE public.backtest_results_id_seq OWNED BY public.backtest_results.id;
        """
    )
    op.execute(
        """
        CREATE TABLE public.block_trade (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            price numeric(12,4),
            vol bigint,
            amount numeric(20,4),
            buyer character varying NOT NULL,
            seller character varying NOT NULL,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.daily_indicators (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            pe numeric(12,4),
            pe_ttm numeric(12,4),
            pb numeric(12,4),
            ps numeric(12,4),
            ps_ttm numeric(12,4),
            dv_ratio numeric(12,4),
            dv_ttm numeric(12,4),
            total_mv numeric(20,4),
            circ_mv numeric(20,4),
            total_share bigint,
            float_share bigint,
            free_share bigint,
            turnover_rate numeric(12,4),
            turnover_rate_f numeric(12,4),
            volume_ratio numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.daily_quotes (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            open numeric(12,4),
            high numeric(12,4),
            low numeric(12,4),
            close numeric(12,4),
            pre_close numeric(12,4),
            change numeric(12,4),
            pct_chg numeric(8,4),
            vol bigint,
            amount numeric(20,4),
            adj_factor numeric(20,12),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.dividend (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date NOT NULL,
            div_proc character varying,
            stk_div numeric(12,4),
            stk_bo_rate numeric(12,4),
            stk_co_rate numeric(12,4),
            cash_div numeric(12,4),
            cash_div_tax numeric(12,4),
            record_date date,
            ex_date date,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.express (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date NOT NULL,
            type character varying,
            revenue numeric(20,4),
            n_income numeric(20,4),
            total_profit numeric(20,4),
            yoy_sales numeric(12,4),
            yoy_profit numeric(12,4),
            yoy_dedu_np numeric(12,4),
            deduct_profit numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.fina_audit (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date,
            audit_result character varying,
            audit_sign character varying,
            audit_fees numeric(20,4),
            audit_agency character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.fina_forecast (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date NOT NULL,
            type character varying,
            p_change_min numeric(12,4),
            p_change_max numeric(12,4),
            net_profit_min numeric(20,4),
            net_profit_max numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.fina_mainbz (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date,
            bz_item character varying NOT NULL,
            bz_sales numeric(20,4),
            bz_profit numeric(20,4),
            bz_cost numeric(20,4),
            curr_type character varying,
            update_flag character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.financial_reports (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date NOT NULL,
            report_type character varying,
            total_revenue numeric(20,4),
            revenue numeric(20,4),
            n_income numeric(20,4),
            n_income_attr_p numeric(20,4),
            total_assets numeric(20,4),
            total_liab numeric(20,4),
            total_hldr_eqy_exc_min_int numeric(20,4),
            roe numeric(12,4),
            roe_dt numeric(12,4),
            grossprofit_margin numeric(12,4),
            netprofit_margin numeric(12,4),
            debt_to_assets numeric(12,4),
            or_yoy numeric(12,4),
            netprofit_yoy numeric(12,4),
            goodwill numeric(20,4),
            audit_result character varying,
            n_cashflow_act numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now(),
            money_cap numeric(20,4),
            accounts_receiv numeric(20,4)
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.index_daily (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            close numeric(12,4),
            open numeric(12,4),
            high numeric(12,4),
            low numeric(12,4),
            pre_close numeric(12,4),
            change numeric(12,4),
            pct_chg numeric(8,4),
            vol bigint,
            amount numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.index_dailybasic (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            total_mv numeric(20,4),
            float_mv numeric(20,4),
            total_share bigint,
            float_share bigint,
            free_share bigint,
            turnover_rate numeric(12,4),
            turnover_rate_f numeric(12,4),
            pe numeric(12,4),
            pe_ttm numeric(12,4),
            pb numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.index_weight (
            index_code character varying NOT NULL,
            con_code character varying NOT NULL,
            trade_date date NOT NULL,
            weight numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.limit_list (
            trade_date date NOT NULL,
            ts_code character varying NOT NULL,
            name character varying,
            close numeric(12,4),
            pct_chg numeric(8,4),
            fd_amount numeric(20,4),
            first_time character varying,
            last_time character varying,
            open_times integer,
            limit_type character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now(),
            industry character varying,
            amount numeric(20,4),
            limit_amount numeric(20,4),
            float_mv numeric(20,4),
            total_mv numeric(20,4),
            turnover_ratio numeric(12,4),
            up_stat character varying,
            limit_times integer
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.macro_economy (
            period date NOT NULL,
            m2 numeric(20,4),
            m2_yoy numeric(12,4),
            m1 numeric(20,4),
            m1_yoy numeric(12,4),
            m0 numeric(20,4),
            m0_yoy numeric(12,4),
            cpi numeric(12,4),
            ppi numeric(12,4),
            created_at timestamp without time zone DEFAULT now(),
            publish_date date,
            updated_at timestamp without time zone DEFAULT now(),
            gdp numeric(20,4),
            gdp_yoy numeric(12,4),
            pi numeric(20,4),
            pi_yoy numeric(12,4),
            si numeric(20,4),
            si_yoy numeric(12,4),
            ti numeric(20,4),
            ti_yoy numeric(12,4)
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.margin_daily (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            rzye numeric(20,4),
            rqye numeric(20,4),
            rzmre numeric(20,4),
            rqyl numeric(20,4),
            rzrqye numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.market_news (
            id integer NOT NULL,
            content character varying,
            content_hash character varying(64) NOT NULL,
            tags character varying,
            publish_time timestamp without time zone NOT NULL,
            source character varying,
            created_at timestamp without time zone DEFAULT now(),
            ts_code character varying,
            title character varying,
            url character varying,
            source_kind character varying(32),
            category_l1 character varying(32),
            category_l2 character varying(64),
            sentiment character varying(16),
            sentiment_score double precision,
            sentiment_conf double precision,
            sentiment_model character varying(32),
            analysis_metadata jsonb
        );
        """
    )
    op.execute(
        """
        CREATE SEQUENCE public.market_news_id_seq
            AS integer
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )
    op.execute(
        """
        ALTER SEQUENCE public.market_news_id_seq OWNED BY public.market_news.id;
        """
    )
    op.execute(
        """
        CREATE TABLE public.moneyflow_daily (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            buy_sm_vol bigint,
            buy_sm_amount numeric(20,4),
            sell_sm_vol bigint,
            sell_sm_amount numeric(20,4),
            buy_md_vol bigint,
            buy_md_amount numeric(20,4),
            sell_md_vol bigint,
            sell_md_amount numeric(20,4),
            buy_lg_vol bigint,
            buy_lg_amount numeric(20,4),
            sell_lg_vol bigint,
            sell_lg_amount numeric(20,4),
            buy_elg_vol bigint,
            buy_elg_amount numeric(20,4),
            sell_elg_vol bigint,
            sell_elg_amount numeric(20,4),
            net_mf_vol bigint,
            net_mf_amount numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.moneyflow_hsgt (
            trade_date date NOT NULL,
            ggt_ss numeric(20,4),
            ggt_sz numeric(20,4),
            hgt numeric(20,4),
            sgt numeric(20,4),
            north_money numeric(20,4),
            south_money numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.news_risk_brief (
            ts_code character varying NOT NULL,
            input_hash character varying(64) NOT NULL,
            window_start timestamp without time zone NOT NULL,
            window_end timestamp without time zone NOT NULL,
            analysis_status character varying(24) NOT NULL,
            risk_level character varying(16),
            confidence integer,
            summary character varying,
            events jsonb,
            evidence_news_ids jsonb,
            coverage jsonb,
            model_id character varying,
            analysis_profile character varying(64) NOT NULL,
            prompt_version character varying(32) NOT NULL,
            created_at timestamp without time zone DEFAULT now() NOT NULL,
            updated_at timestamp without time zone DEFAULT now() NOT NULL,
            generated_at timestamp without time zone,
            execution_metadata jsonb
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.northbound_holding (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            name character varying,
            vol bigint,
            ratio numeric(12,4),
            exchange character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.pledge_detail (
            ts_code character varying NOT NULL,
            ann_date date NOT NULL,
            holder_name character varying(100) NOT NULL,
            start_date date NOT NULL,
            pledge_amount numeric(20,4) NOT NULL,
            end_date date,
            is_release character varying(2),
            release_date date,
            pledgor character varying(100),
            holding_amount numeric(20,4),
            pledged_amount numeric(20,4),
            p_total_ratio numeric(12,4),
            h_total_ratio numeric(12,4),
            is_buyback character varying(2),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.pledge_stat (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date,
            pledge_count integer,
            unrest_pledge numeric(20,4),
            rest_pledge numeric(20,4),
            total_share numeric(20,4),
            pledge_ratio numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.repurchase (
            ts_code character varying NOT NULL,
            ann_date date NOT NULL,
            end_date date,
            proc character varying,
            exp_date date,
            vol bigint,
            amount numeric(20,4),
            high_limit numeric(12,4),
            low_limit numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.screening_history (
            id bigint NOT NULL,
            run_id character varying(64) NOT NULL,
            trade_date date NOT NULL,
            strategy_name character varying NOT NULL,
            ts_code character varying NOT NULL,
            name character varying,
            close numeric(12,4),
            pct_chg numeric(8,4),
            industry character varying,
            vol bigint,
            amount numeric(20,4),
            turnover_rate numeric(12,4),
            pe_ttm numeric(12,4),
            pb numeric(12,4),
            ps_ttm numeric(12,4),
            dv_ttm numeric(12,4),
            total_mv numeric(20,4),
            circ_mv numeric(20,4),
            roe numeric(12,4),
            grossprofit_margin numeric(12,4),
            debt_to_assets numeric(12,4),
            or_yoy numeric(12,4),
            netprofit_yoy numeric(12,4),
            t1_price numeric(12,4),
            t1_pct numeric(8,4),
            t5_price numeric(12,4),
            t5_pct numeric(8,4),
            index_pct numeric(8,4),
            alpha numeric(12,4),
            ai_score numeric(12,4),
            ai_reason character varying,
            prediction_result character varying,
            review_status character varying DEFAULT 'PENDING'::character varying,
            params_snapshot jsonb,
            created_at timestamp without time zone DEFAULT now(),
            benchmark_code character varying(20),
            exec_warnings jsonb,
            filter_attribution jsonb,
            conclusion_label character varying(20),
            execution_metadata jsonb,
            block_amount_wan numeric(20,4),
            block_vol_wanshare numeric(20,4),
            ai_status character varying(20)
        );
        """
    )
    op.execute(
        """
        CREATE SEQUENCE public.screening_history_id_seq
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )
    op.execute(
        """
        ALTER SEQUENCE public.screening_history_id_seq OWNED BY public.screening_history.id;
        """
    )
    op.execute(
        """
        CREATE TABLE public.screening_thinking (
            id integer NOT NULL,
            history_id bigint NOT NULL,
            thinking character varying,
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE SEQUENCE public.screening_thinking_id_seq
            AS integer
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )
    op.execute(
        """
        ALTER SEQUENCE public.screening_thinking_id_seq OWNED BY public.screening_thinking.id;
        """
    )
    op.execute(
        """
        CREATE TABLE public.share_float (
            ts_code character varying NOT NULL,
            ann_date date,
            float_date date NOT NULL,
            float_share numeric(20,4),
            float_ratio numeric(8,4),
            holder_name character varying(100) NOT NULL,
            share_type character varying(50),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.shibor_daily (
            record_date date NOT NULL,
            on_rate numeric(12,4),
            week_1 numeric(12,4),
            week_2 numeric(12,4),
            month_1 numeric(12,4),
            month_3 numeric(12,4),
            month_6 numeric(12,4),
            month_9 numeric(12,4),
            year_1 numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now(),
            lpr_1y numeric(12,4),
            lpr_5y numeric(12,4)
        );
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.step_persistence_conv_branches (
            conversation_id text NOT NULL,
            entry_id text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.step_persistence_conv_entries (
            id text NOT NULL,
            parent_id text,
            kind text NOT NULL,
            sha256 text NOT NULL,
            root_id text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.step_persistence_conv_messages (
            sha256 text NOT NULL,
            message text NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.step_persistence_conv_records (
            conversation_id text NOT NULL,
            revision text NOT NULL,
            head_id text,
            scope text,
            updated_at timestamp with time zone NOT NULL,
            record text NOT NULL,
            title text,
            metadata text
        )
        """
    )
    op.execute(
        """
        CREATE TABLE public.stk_holdernumber (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date,
            holder_num bigint,
            holder_num_change bigint,
            holder_num_ratio numeric(12,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stk_holdertrade (
            ts_code character varying NOT NULL,
            ann_date date NOT NULL,
            holder_name character varying(100) NOT NULL,
            holder_type character varying(2),
            in_de character varying(2) NOT NULL,
            change_vol numeric(20,4),
            change_ratio numeric(8,4),
            after_share numeric(20,4),
            after_ratio numeric(8,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stk_limit (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            pre_close numeric(12,4),
            up_limit numeric(12,4),
            down_limit numeric(12,4),
            limit_type character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stock_basic (
            ts_code character varying NOT NULL,
            symbol character varying,
            name character varying,
            area character varying,
            industry character varying,
            market character varying,
            list_date date,
            list_status character varying,
            delist_date date,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now(),
            CONSTRAINT ck_stock_basic_valid_ts_code_format CHECK (((ts_code)::text ~ '^[0-9]{6}\\.[A-Z]{2}$'::text))
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stock_concepts (
            ts_code character varying NOT NULL,
            concept_name character varying,
            concept_id character varying NOT NULL,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stock_name_history (
            ts_code character varying NOT NULL,
            start_date date NOT NULL,
            name character varying,
            end_date date,
            ann_date date,
            change_reason character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.stock_sync_status (
            ts_code character varying NOT NULL,
            step4_completed_at timestamp without time zone,
            sync_version integer DEFAULT 1,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.suspend_d (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            suspend_timing character varying,
            suspend_type character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.sw_industry_classify (
            index_code character varying NOT NULL,
            index_name character varying,
            sw_level character varying(2) NOT NULL,
            industry_code character varying,
            industry_name character varying,
            parent_code character varying,
            is_sw character varying(1),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.sw_industry_member (
            ts_code character varying NOT NULL,
            l3_code character varying NOT NULL,
            in_date date NOT NULL,
            l1_code character varying,
            l1_name character varying,
            l2_code character varying,
            l2_name character varying,
            l3_name character varying,
            name character varying,
            out_date date,
            is_new character varying(1),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.sync_empty_days (
            table_name character varying NOT NULL,
            trade_date date NOT NULL,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.sync_status (
            table_name character varying NOT NULL,
            last_sync_date date,
            last_data_date date,
            record_count integer,
            status character varying,
            last_result_status character varying,
            error_message character varying,
            error_count integer,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.task_history (
            id character varying NOT NULL,
            name character varying NOT NULL,
            task_type character varying NOT NULL,
            status character varying NOT NULL,
            progress numeric(5,2) DEFAULT '0'::numeric,
            description character varying,
            error character varying,
            result character varying,
            created_at timestamp without time zone DEFAULT now() NOT NULL,
            started_at timestamp without time zone,
            completed_at timestamp without time zone,
            persist_seq integer DEFAULT 0 NOT NULL,
            unique_key character varying,
            factory_key character varying,
            retry_kwargs character varying
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.top10_holders (
            ts_code character varying NOT NULL,
            end_date date NOT NULL,
            ann_date date,
            holder_name character varying NOT NULL,
            hold_amount bigint,
            hold_ratio numeric(12,4),
            hold_float_ratio numeric(12,4),
            hold_change bigint,
            holder_type character varying,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.top_inst (
            ts_code character varying NOT NULL,
            trade_date date NOT NULL,
            exalter character varying NOT NULL,
            side character varying(2) NOT NULL,
            reason character varying NOT NULL,
            buy numeric(20,4),
            buy_rate numeric(12,4),
            sell numeric(20,4),
            sell_rate numeric(12,4),
            net_buy numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.top_list (
            trade_date date NOT NULL,
            ts_code character varying NOT NULL,
            reason character varying NOT NULL,
            name character varying,
            close numeric(12,4),
            pct_change numeric(8,4),
            turnover_rate numeric(12,4),
            amount numeric(20,4),
            l_sell numeric(20,4),
            l_buy numeric(20,4),
            l_amount numeric(20,4),
            net_amount numeric(20,4),
            net_rate numeric(12,4),
            amount_rate numeric(12,4),
            float_values numeric(20,4),
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.trade_cal (
            cal_date date NOT NULL,
            exchange character varying,
            is_open integer,
            pretrade_date date,
            updated_at timestamp without time zone DEFAULT now(),
            created_at timestamp without time zone DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE public.watchlist (
            id bigint NOT NULL,
            ts_code character varying NOT NULL,
            stock_name character varying,
            added_at timestamp without time zone DEFAULT now(),
            note character varying,
            added_trade_date date,
            added_price numeric(24,6)
        );
        """
    )
    op.execute(
        """
        CREATE SEQUENCE public.watchlist_id_seq
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )
    op.execute(
        """
        ALTER SEQUENCE public.watchlist_id_seq OWNED BY public.watchlist.id;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.backtest_results ALTER COLUMN id SET DEFAULT nextval('public.backtest_results_id_seq'::regclass);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.market_news ALTER COLUMN id SET DEFAULT nextval('public.market_news_id_seq'::regclass);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_history ALTER COLUMN id SET DEFAULT nextval('public.screening_history_id_seq'::regclass);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_thinking ALTER COLUMN id SET DEFAULT nextval('public.screening_thinking_id_seq'::regclass);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.watchlist ALTER COLUMN id SET DEFAULT nextval('public.watchlist_id_seq'::regclass);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT agent_artifact_user_scope_version UNIQUE (user_scope, artifact_id, artifact_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_asset_version
            ADD CONSTRAINT agent_asset_version_user_scope_version UNIQUE (user_scope, asset_id, asset_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT agent_body_payload_owner_tuple UNIQUE (user_scope, owner_kind, owner_id, owner_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT agent_body_payload_user_scope_body_ref UNIQUE (user_scope, body_ref);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_cleanup_job
            ADD CONSTRAINT agent_cleanup_job_user_scope_cleanup_job_id UNIQUE (user_scope, cleanup_job_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT agent_command_user_scope_command_record_id UNIQUE (user_scope, command_record_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT agent_command_user_target_client UNIQUE (user_scope, target_id, client_command_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT agent_decision_user_scope_decision_id UNIQUE (user_scope, decision_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_execution
            ADD CONSTRAINT agent_execution_user_scope_execution_id UNIQUE (user_scope, execution_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT agent_message_session_event UNIQUE (session_id, event_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT agent_message_session_seq UNIQUE (session_id, session_seq);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT agent_message_user_scope_message_id UNIQUE (user_scope, message_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT agent_operation_user_scope_operation_id UNIQUE (user_scope, operation_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT agent_operation_workflow_step_call_ordinal UNIQUE (workflow_id, step_id, call_kind, ordinal);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_read_mark
            ADD CONSTRAINT agent_read_mark_user_kind_target UNIQUE (user_scope, marker_kind, target_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_read_mark
            ADD CONSTRAINT agent_read_mark_user_scope_marker_id UNIQUE (user_scope, marker_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_resource_slot
            ADD CONSTRAINT agent_resource_slot_user_scope_slot_id UNIQUE (user_scope, slot_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT agent_round_execution_round_number UNIQUE (execution_id, round_number);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT agent_round_user_scope_round_id UNIQUE (user_scope, round_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT agent_round_workflow_id UNIQUE (workflow_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_session
            ADD CONSTRAINT agent_session_user_scope_session_id UNIQUE (user_scope, session_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT agent_source_link_source_consumer UNIQUE (source_id, source_version, consumer_kind, consumer_id, consumer_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT agent_source_link_user_scope_link_id UNIQUE (user_scope, link_id);
        """
    )
    op.execute(
        """
        ALTER TABLE public.agent_body_payload
            ADD CONSTRAINT ck_agent_body_payload_owner_identity CHECK ((((owner_kind = 'message'::text) AND (message_id = owner_id) AND (owner_version = '1'::text)) OR ((owner_kind = 'artifact'::text) AND (artifact_id = owner_id) AND (artifact_version IS NOT NULL) AND (owner_version = (artifact_version)::text)) OR ((owner_kind = 'asset'::text) AND (asset_id = owner_id) AND (asset_version = owner_version)))) NOT VALID;
        """
    )
    op.execute(
        """
        ALTER TABLE public.agent_source_link
            ADD CONSTRAINT ck_agent_source_link_derived_asset_pair CHECK (((derived_asset_id IS NULL) = (derived_asset_version IS NULL))) NOT VALID;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT pk_agent_artifact PRIMARY KEY (artifact_id, artifact_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_asset_version
            ADD CONSTRAINT pk_agent_asset_version PRIMARY KEY (asset_id, asset_version);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT pk_agent_body_payload PRIMARY KEY (body_ref);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_cleanup_job
            ADD CONSTRAINT pk_agent_cleanup_job PRIMARY KEY (cleanup_job_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT pk_agent_command PRIMARY KEY (command_record_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT pk_agent_decision PRIMARY KEY (decision_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_execution
            ADD CONSTRAINT pk_agent_execution PRIMARY KEY (execution_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT pk_agent_message PRIMARY KEY (message_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT pk_agent_operation PRIMARY KEY (operation_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_read_mark
            ADD CONSTRAINT pk_agent_read_mark PRIMARY KEY (marker_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_resource_slot
            ADD CONSTRAINT pk_agent_resource_slot PRIMARY KEY (slot_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT pk_agent_round PRIMARY KEY (round_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_session
            ADD CONSTRAINT pk_agent_session PRIMARY KEY (session_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT pk_agent_source_link PRIMARY KEY (link_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.ai_attempt
            ADD CONSTRAINT pk_ai_attempt PRIMARY KEY (attempt_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.ai_invocation
            ADD CONSTRAINT pk_ai_invocation PRIMARY KEY (invocation_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.ai_usage_monthly
            ADD CONSTRAINT pk_ai_usage_monthly PRIMARY KEY (month, aggregation_scope, grouping_key);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.app_state
            ADD CONSTRAINT pk_app_state PRIMARY KEY (config_key);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.backtest_results
            ADD CONSTRAINT pk_backtest_results PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.block_trade
            ADD CONSTRAINT pk_block_trade PRIMARY KEY (ts_code, trade_date, buyer, seller);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.daily_indicators
            ADD CONSTRAINT pk_daily_indicators PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.daily_quotes
            ADD CONSTRAINT pk_daily_quotes PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.dividend
            ADD CONSTRAINT pk_dividend PRIMARY KEY (ts_code, end_date, ann_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.express
            ADD CONSTRAINT pk_express PRIMARY KEY (ts_code, end_date, ann_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.fina_audit
            ADD CONSTRAINT pk_fina_audit PRIMARY KEY (ts_code, end_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.fina_forecast
            ADD CONSTRAINT pk_fina_forecast PRIMARY KEY (ts_code, end_date, ann_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.fina_mainbz
            ADD CONSTRAINT pk_fina_mainbz PRIMARY KEY (ts_code, end_date, bz_item);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.financial_reports
            ADD CONSTRAINT pk_financial_reports PRIMARY KEY (ts_code, end_date, ann_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.index_daily
            ADD CONSTRAINT pk_index_daily PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.index_dailybasic
            ADD CONSTRAINT pk_index_dailybasic PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.index_weight
            ADD CONSTRAINT pk_index_weight PRIMARY KEY (index_code, con_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.limit_list
            ADD CONSTRAINT pk_limit_list PRIMARY KEY (trade_date, ts_code);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.macro_economy
            ADD CONSTRAINT pk_macro_economy PRIMARY KEY (period);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.margin_daily
            ADD CONSTRAINT pk_margin_daily PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.market_news
            ADD CONSTRAINT pk_market_news PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.moneyflow_daily
            ADD CONSTRAINT pk_moneyflow_daily PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.moneyflow_hsgt
            ADD CONSTRAINT pk_moneyflow_hsgt PRIMARY KEY (trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.news_risk_brief
            ADD CONSTRAINT pk_news_risk_brief PRIMARY KEY (ts_code, input_hash);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.northbound_holding
            ADD CONSTRAINT pk_northbound_holding PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.pledge_detail
            ADD CONSTRAINT pk_pledge_detail PRIMARY KEY (ts_code, ann_date, holder_name, start_date, pledge_amount);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.pledge_stat
            ADD CONSTRAINT pk_pledge_stat PRIMARY KEY (ts_code, end_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.repurchase
            ADD CONSTRAINT pk_repurchase PRIMARY KEY (ts_code, ann_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_history
            ADD CONSTRAINT pk_screening_history PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_thinking
            ADD CONSTRAINT pk_screening_thinking PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.share_float
            ADD CONSTRAINT pk_share_float PRIMARY KEY (ts_code, float_date, holder_name);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.shibor_daily
            ADD CONSTRAINT pk_shibor_daily PRIMARY KEY (record_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stk_holdernumber
            ADD CONSTRAINT pk_stk_holdernumber PRIMARY KEY (ts_code, end_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stk_holdertrade
            ADD CONSTRAINT pk_stk_holdertrade PRIMARY KEY (ts_code, ann_date, holder_name, in_de);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stk_limit
            ADD CONSTRAINT pk_stk_limit PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stock_basic
            ADD CONSTRAINT pk_stock_basic PRIMARY KEY (ts_code);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stock_concepts
            ADD CONSTRAINT pk_stock_concepts PRIMARY KEY (ts_code, concept_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stock_name_history
            ADD CONSTRAINT pk_stock_name_history PRIMARY KEY (ts_code, start_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.stock_sync_status
            ADD CONSTRAINT pk_stock_sync_status PRIMARY KEY (ts_code);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.suspend_d
            ADD CONSTRAINT pk_suspend_d PRIMARY KEY (ts_code, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.sw_industry_classify
            ADD CONSTRAINT pk_sw_industry_classify PRIMARY KEY (index_code, sw_level);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.sw_industry_member
            ADD CONSTRAINT pk_sw_industry_member PRIMARY KEY (ts_code, l3_code, in_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.sync_empty_days
            ADD CONSTRAINT pk_sync_empty_days PRIMARY KEY (table_name, trade_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.sync_status
            ADD CONSTRAINT pk_sync_status PRIMARY KEY (table_name);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.task_history
            ADD CONSTRAINT pk_task_history PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.top10_holders
            ADD CONSTRAINT pk_top10_holders PRIMARY KEY (ts_code, end_date, holder_name);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.top_inst
            ADD CONSTRAINT pk_top_inst PRIMARY KEY (ts_code, trade_date, exalter, side, reason);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.top_list
            ADD CONSTRAINT pk_top_list PRIMARY KEY (trade_date, ts_code, reason);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.trade_cal
            ADD CONSTRAINT pk_trade_cal PRIMARY KEY (cal_date);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.watchlist
            ADD CONSTRAINT pk_watchlist PRIMARY KEY (id);
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_branches_pkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_branches
                    ADD CONSTRAINT step_persistence_conv_branches_pkey PRIMARY KEY (conversation_id, entry_id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_entries_pkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_entries
                    ADD CONSTRAINT step_persistence_conv_entries_pkey PRIMARY KEY (id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_messages_pkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_messages
                    ADD CONSTRAINT step_persistence_conv_messages_pkey PRIMARY KEY (sha256);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_records_pkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_records
                    ADD CONSTRAINT step_persistence_conv_records_pkey PRIMARY KEY (conversation_id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.backtest_results
            ADD CONSTRAINT uq_backtest_results_run_id UNIQUE (run_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.market_news
            ADD CONSTRAINT uq_market_news_hash_time UNIQUE (content_hash, publish_time);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_history
            ADD CONSTRAINT uq_screening_history_dat_strategy_code_run UNIQUE (trade_date, strategy_name, ts_code, run_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_thinking
            ADD CONSTRAINT uq_screening_thinking_history_id UNIQUE (history_id);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.watchlist
            ADD CONSTRAINT uq_watchlist_ts_code UNIQUE (ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_artifact_execution ON public.agent_artifact USING btree (execution_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_artifact_kind ON public.agent_artifact USING btree (artifact_kind);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_artifact_round ON public.agent_artifact USING btree (round_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_artifact_session_recent ON public.agent_artifact USING btree (session_id, published_at DESC);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_asset_version_asset ON public.agent_asset_version USING btree (asset_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_asset_version_disabled ON public.agent_asset_version USING btree (tombstoned) WHERE tombstoned;
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_cleanup_job_owner ON public.agent_cleanup_job USING btree (owner_ref);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_cleanup_job_phase ON public.agent_cleanup_job USING btree (phase);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_command_delivery ON public.agent_command USING btree (delivery_state);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_command_transfer_id ON public.agent_command USING btree (user_scope, transfer_id) WHERE (transfer_id IS NOT NULL);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_command_transfer_source_claimed ON public.agent_command USING btree (user_scope, transfer_source_kind, transfer_source_id, transfer_source_revision) WHERE transfer_source_claimed;
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_decision_execution ON public.agent_decision USING btree (execution_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_decision_expires ON public.agent_decision USING btree (expires_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_decision_grant ON public.agent_decision USING btree (grant_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_decision_round ON public.agent_decision USING btree (round_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_execution_comparison_group ON public.agent_execution USING btree (comparison_group_ref);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_execution_display_owner ON public.agent_execution USING btree (display_state, owner_epoch);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_execution_intent_key ON public.agent_execution USING btree (user_scope, source_module, business_request_id) WHERE (execution_kind = ANY (ARRAY['root'::text, 'comparison_lane'::text]));
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_execution_parent ON public.agent_execution USING btree (parent_execution_id);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_execution_parent_node ON public.agent_execution USING btree (parent_execution_id, node_id) WHERE (parent_execution_id IS NOT NULL);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_execution_session_recent ON public.agent_execution USING btree (session_id, updated_at DESC);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_message_execution_seq ON public.agent_message USING btree (execution_id, execution_seq) WHERE (execution_id IS NOT NULL);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_message_history_public ON public.agent_message USING btree (user_scope, session_id, session_seq) WHERE ((event_kind = 'public_message_saved'::text) AND (search_text IS NOT NULL));
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_message_node ON public.agent_message USING btree (node_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_message_round ON public.agent_message USING btree (round_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_message_search ON public.agent_message USING gin (to_tsvector('simple'::regconfig, search_text)) WHERE (search_text IS NOT NULL);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_operation_artifact ON public.agent_operation USING btree (artifact_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_operation_open ON public.agent_operation USING btree (phase) WHERE (phase = ANY (ARRAY['prepared'::text, 'dispatch_claimed'::text, 'dispatched'::text, 'unknown'::text]));
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_operation_owner ON public.agent_operation USING btree (owner_epoch);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_operation_tool_call ON public.agent_operation USING btree (tool_call_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_operation_workflow_step ON public.agent_operation USING btree (workflow_id, step_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_resource_slot_open ON public.agent_resource_slot USING btree (released_at) WHERE (released_at IS NULL);
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX idx_agent_round_active ON public.agent_round USING btree (execution_id) WHERE active_round;
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_session_archived ON public.agent_session USING btree (user_scope, archived);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_session_directory ON public.agent_session USING btree (user_scope, pinned DESC, updated_at DESC, session_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_source_link_consumer ON public.agent_source_link USING btree (consumer_kind, consumer_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_source_link_disabled ON public.agent_source_link USING btree (disabled_inherited) WHERE disabled_inherited;
        """
    )
    op.execute(
        """
        CREATE INDEX idx_agent_source_link_source ON public.agent_source_link USING btree (source_id, source_version);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_ai_attempt_connection_created ON public.ai_attempt USING btree (connection_id, created_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_ai_attempt_invocation ON public.ai_attempt USING btree (invocation_id);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_ai_attempt_window_expiry ON public.ai_attempt USING btree (usage_window_expires_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_ai_invocation_owner_lease ON public.ai_invocation USING btree (owner_session_id, owner_lease_expires_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_ai_invocation_scenario_created ON public.ai_invocation USING btree (scenario_id, created_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_index_daily_date_code ON public.index_daily USING btree (trade_date, ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_market_news_pub_source ON public.market_news USING btree (publish_time, source);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_market_news_source_kind_pub_time ON public.market_news USING btree (source_kind, publish_time);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_market_news_ts_code ON public.market_news USING btree (ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_news_risk_brief_ts_code_window_created ON public.news_risk_brief USING btree (ts_code, window_start, window_end, created_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_sh_date_code ON public.screening_history USING btree (trade_date, ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_sh_date_strategy ON public.screening_history USING btree (trade_date, strategy_name);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_sh_params_gin ON public.screening_history USING gin (params_snapshot jsonb_path_ops);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_sh_pending ON public.screening_history USING btree (review_status) WHERE review_status IN ('PENDING', 'T1_DONE') OR (review_status IS NULL);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_sh_prediction_result ON public.screening_history USING btree (prediction_result) WHERE (prediction_result IS NOT NULL);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_task_history_completed ON public.task_history USING btree (completed_at);
        """
    )
    op.execute(
        """
        CREATE INDEX idx_task_history_status_created ON public.task_history USING btree (status, created_at);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_backtest_results_date ON public.backtest_results USING btree (executed_at);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_backtest_results_strategy ON public.backtest_results USING btree (strategy_name);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_daily_indicators_date_code ON public.daily_indicators USING btree (trade_date, ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_daily_quotes_date_code ON public.daily_quotes USING btree (trade_date, ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_dividend_ann_date ON public.dividend USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_express_ann_date ON public.express USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_fina_forecast_ann_date ON public.fina_forecast USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_fina_mainbz_end_date ON public.fina_mainbz USING btree (end_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_financial_reports_ann_date ON public.financial_reports USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_financial_reports_end_date ON public.financial_reports USING btree (end_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_financial_reports_ts_code_ann_date ON public.financial_reports USING btree (ts_code, ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_index_weight_trade_date ON public.index_weight USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_limit_list_ts_code ON public.limit_list USING btree (ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_macro_economy_publish_date ON public.macro_economy USING btree (publish_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_margin_daily_trade_date ON public.margin_daily USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_moneyflow_daily_date_code ON public.moneyflow_daily USING btree (trade_date, ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_northbound_holding_trade_date ON public.northbound_holding USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_pledge_detail_ann_date ON public.pledge_detail USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_pledge_detail_start_date ON public.pledge_detail USING btree (start_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_repurchase_ann_date ON public.repurchase USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_share_float_ann_date ON public.share_float USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_share_float_float_date ON public.share_float USING btree (float_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_stk_holdernumber_end_date ON public.stk_holdernumber USING btree (end_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_stk_holdertrade_ann_date ON public.stk_holdertrade USING btree (ann_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_stk_limit_trade_date ON public.stk_limit USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_stock_concepts_concept_id ON public.stock_concepts USING btree (concept_id);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_suspend_d_trade_date ON public.suspend_d USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_sw_industry_classify_industry_code ON public.sw_industry_classify USING btree (industry_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_sw_industry_classify_sw_level ON public.sw_industry_classify USING btree (sw_level);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_sw_industry_member_l2_code ON public.sw_industry_member USING btree (l2_code);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_task_history_created_at ON public.task_history USING btree (created_at);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_top10_holders_holder_name ON public.top10_holders USING btree (holder_name);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_top_inst_trade_date ON public.top_inst USING btree (trade_date);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_top_list_ts_code ON public.top_list USING btree (ts_code);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_branches_entry ON public.step_persistence_conv_branches USING btree (entry_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_entries_parent ON public.step_persistence_conv_entries USING btree (parent_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_entries_sha256 ON public.step_persistence_conv_entries USING btree (sha256);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_records_head ON public.step_persistence_conv_records USING btree (head_id);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_records_scope ON public.step_persistence_conv_records USING btree (scope, updated_at DESC);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS step_persistence_conv_records_updated_at ON public.step_persistence_conv_records USING btree (updated_at DESC);
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT fk_agent_artifact_body FOREIGN KEY (user_scope, body_ref) REFERENCES public.agent_body_payload(user_scope, body_ref) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT fk_agent_artifact_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT fk_agent_artifact_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_artifact
            ADD CONSTRAINT fk_agent_artifact_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_asset_version
            ADD CONSTRAINT fk_agent_asset_version_body FOREIGN KEY (user_scope, body_ref) REFERENCES public.agent_body_payload(user_scope, body_ref) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT fk_agent_body_payload_artifact FOREIGN KEY (user_scope, artifact_id, artifact_version) REFERENCES public.agent_artifact(user_scope, artifact_id, artifact_version) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT fk_agent_body_payload_asset FOREIGN KEY (user_scope, asset_id, asset_version) REFERENCES public.agent_asset_version(user_scope, asset_id, asset_version) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_body_payload
            ADD CONSTRAINT fk_agent_body_payload_message FOREIGN KEY (user_scope, message_id) REFERENCES public.agent_message(user_scope, message_id) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT fk_agent_command_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT fk_agent_command_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_command
            ADD CONSTRAINT fk_agent_command_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT fk_agent_decision_answer_command FOREIGN KEY (user_scope, answer_command_id) REFERENCES public.agent_command(user_scope, command_record_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT fk_agent_decision_dispatch_operation FOREIGN KEY (user_scope, dispatch_operation_id) REFERENCES public.agent_operation(user_scope, operation_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT fk_agent_decision_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT fk_agent_decision_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_decision
            ADD CONSTRAINT fk_agent_decision_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_execution
            ADD CONSTRAINT fk_agent_execution_current_round FOREIGN KEY (user_scope, current_round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_execution
            ADD CONSTRAINT fk_agent_execution_parent FOREIGN KEY (user_scope, parent_execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_execution
            ADD CONSTRAINT fk_agent_execution_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT fk_agent_message_body FOREIGN KEY (user_scope, body_ref) REFERENCES public.agent_body_payload(user_scope, body_ref) DEFERRABLE INITIALLY DEFERRED;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT fk_agent_message_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT fk_agent_message_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_message
            ADD CONSTRAINT fk_agent_message_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT fk_agent_operation_artifact FOREIGN KEY (user_scope, artifact_id, artifact_version) REFERENCES public.agent_artifact(user_scope, artifact_id, artifact_version) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT fk_agent_operation_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT fk_agent_operation_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_operation
            ADD CONSTRAINT fk_agent_operation_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_read_mark
            ADD CONSTRAINT fk_agent_read_mark_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_resource_slot
            ADD CONSTRAINT fk_agent_resource_slot_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_resource_slot
            ADD CONSTRAINT fk_agent_resource_slot_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT fk_agent_round_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT fk_agent_round_plan_asset FOREIGN KEY (user_scope, plan_asset_id, plan_asset_version) REFERENCES public.agent_asset_version(user_scope, asset_id, asset_version) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_round
            ADD CONSTRAINT fk_agent_round_previous FOREIGN KEY (user_scope, previous_round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_session
            ADD CONSTRAINT fk_agent_session_draft_transfer FOREIGN KEY (user_scope, draft_transfer_ref) REFERENCES public.agent_command(user_scope, command_record_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_session
            ADD CONSTRAINT fk_agent_session_parent FOREIGN KEY (user_scope, parent_session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_artifact FOREIGN KEY (user_scope, artifact_id, artifact_version) REFERENCES public.agent_artifact(user_scope, artifact_id, artifact_version) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_derived FOREIGN KEY (user_scope, derived_asset_id, derived_asset_version) REFERENCES public.agent_asset_version(user_scope, asset_id, asset_version) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_execution FOREIGN KEY (user_scope, execution_id) REFERENCES public.agent_execution(user_scope, execution_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_message FOREIGN KEY (user_scope, message_id) REFERENCES public.agent_message(user_scope, message_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_round FOREIGN KEY (user_scope, round_id) REFERENCES public.agent_round(user_scope, round_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_session FOREIGN KEY (user_scope, session_id) REFERENCES public.agent_session(user_scope, session_id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.agent_source_link
            ADD CONSTRAINT fk_agent_source_link_source FOREIGN KEY (user_scope, source_id, source_version) REFERENCES public.agent_asset_version(user_scope, asset_id, asset_version) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        ALTER TABLE ONLY public.screening_thinking
            ADD CONSTRAINT fk_screening_thinking_history_id_screening_history FOREIGN KEY (history_id) REFERENCES public.screening_history(id) ON DELETE CASCADE;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_branches_entry_id_fkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_branches
                    ADD CONSTRAINT step_persistence_conv_branches_entry_id_fkey FOREIGN KEY (entry_id) REFERENCES public.step_persistence_conv_entries(id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_entries_parent_id_fkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_entries
                    ADD CONSTRAINT step_persistence_conv_entries_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES public.step_persistence_conv_entries(id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_entries_sha256_fkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_entries
                    ADD CONSTRAINT step_persistence_conv_entries_sha256_fkey FOREIGN KEY (sha256) REFERENCES public.step_persistence_conv_messages(sha256);
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'step_persistence_conv_records_head_id_fkey') THEN
                    ALTER TABLE ONLY public.step_persistence_conv_records
                    ADD CONSTRAINT step_persistence_conv_records_head_id_fkey FOREIGN KEY (head_id) REFERENCES public.step_persistence_conv_entries(id);
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    """Drop every table created by this baseline (CASCADE covers FKs/sequences)."""
    op.execute("DROP TABLE IF EXISTS public.agent_artifact CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_asset_version CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_body_payload CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_cleanup_job CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_command CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_decision CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_execution CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_message CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_operation CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_read_mark CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_resource_slot CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_round CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_session CASCADE")
    op.execute("DROP TABLE IF EXISTS public.agent_source_link CASCADE")
    op.execute("DROP TABLE IF EXISTS public.ai_attempt CASCADE")
    op.execute("DROP TABLE IF EXISTS public.ai_invocation CASCADE")
    op.execute("DROP TABLE IF EXISTS public.ai_usage_monthly CASCADE")
    op.execute("DROP TABLE IF EXISTS public.app_state CASCADE")
    op.execute("DROP TABLE IF EXISTS public.backtest_results CASCADE")
    op.execute("DROP TABLE IF EXISTS public.block_trade CASCADE")
    op.execute("DROP TABLE IF EXISTS public.daily_indicators CASCADE")
    op.execute("DROP TABLE IF EXISTS public.daily_quotes CASCADE")
    op.execute("DROP TABLE IF EXISTS public.dividend CASCADE")
    op.execute("DROP TABLE IF EXISTS public.express CASCADE")
    op.execute("DROP TABLE IF EXISTS public.fina_audit CASCADE")
    op.execute("DROP TABLE IF EXISTS public.fina_forecast CASCADE")
    op.execute("DROP TABLE IF EXISTS public.fina_mainbz CASCADE")
    op.execute("DROP TABLE IF EXISTS public.financial_reports CASCADE")
    op.execute("DROP TABLE IF EXISTS public.index_daily CASCADE")
    op.execute("DROP TABLE IF EXISTS public.index_dailybasic CASCADE")
    op.execute("DROP TABLE IF EXISTS public.index_weight CASCADE")
    op.execute("DROP TABLE IF EXISTS public.limit_list CASCADE")
    op.execute("DROP TABLE IF EXISTS public.macro_economy CASCADE")
    op.execute("DROP TABLE IF EXISTS public.margin_daily CASCADE")
    op.execute("DROP TABLE IF EXISTS public.market_news CASCADE")
    op.execute("DROP TABLE IF EXISTS public.moneyflow_daily CASCADE")
    op.execute("DROP TABLE IF EXISTS public.moneyflow_hsgt CASCADE")
    op.execute("DROP TABLE IF EXISTS public.news_risk_brief CASCADE")
    op.execute("DROP TABLE IF EXISTS public.northbound_holding CASCADE")
    op.execute("DROP TABLE IF EXISTS public.pledge_detail CASCADE")
    op.execute("DROP TABLE IF EXISTS public.pledge_stat CASCADE")
    op.execute("DROP TABLE IF EXISTS public.repurchase CASCADE")
    op.execute("DROP TABLE IF EXISTS public.screening_history CASCADE")
    op.execute("DROP TABLE IF EXISTS public.screening_thinking CASCADE")
    op.execute("DROP TABLE IF EXISTS public.share_float CASCADE")
    op.execute("DROP TABLE IF EXISTS public.shibor_daily CASCADE")
    op.execute("DROP TABLE IF EXISTS public.step_persistence_conv_branches CASCADE")
    op.execute("DROP TABLE IF EXISTS public.step_persistence_conv_entries CASCADE")
    op.execute("DROP TABLE IF EXISTS public.step_persistence_conv_messages CASCADE")
    op.execute("DROP TABLE IF EXISTS public.step_persistence_conv_records CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stk_holdernumber CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stk_holdertrade CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stk_limit CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stock_basic CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stock_concepts CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stock_name_history CASCADE")
    op.execute("DROP TABLE IF EXISTS public.stock_sync_status CASCADE")
    op.execute("DROP TABLE IF EXISTS public.suspend_d CASCADE")
    op.execute("DROP TABLE IF EXISTS public.sw_industry_classify CASCADE")
    op.execute("DROP TABLE IF EXISTS public.sw_industry_member CASCADE")
    op.execute("DROP TABLE IF EXISTS public.sync_empty_days CASCADE")
    op.execute("DROP TABLE IF EXISTS public.sync_status CASCADE")
    op.execute("DROP TABLE IF EXISTS public.task_history CASCADE")
    op.execute("DROP TABLE IF EXISTS public.top10_holders CASCADE")
    op.execute("DROP TABLE IF EXISTS public.top_inst CASCADE")
    op.execute("DROP TABLE IF EXISTS public.top_list CASCADE")
    op.execute("DROP TABLE IF EXISTS public.trade_cal CASCADE")
    op.execute("DROP TABLE IF EXISTS public.watchlist CASCADE")
