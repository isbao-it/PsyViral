"""热点推荐与剧本共创服务：建档、幂等、计量和原子持久化编排。"""

from __future__ import annotations

import difflib
import hashlib
from collections.abc import Sequence

from app.agents.creative import ScriptCoauthorAgent, TrendAdvisorAgent
from app.domain.entities import (
    AppendCreativeTurnCommand,
    BindScoringRunCommand,
    CoauthorContextQuery,
    ConfirmDirectionCommand,
    ConfirmedDirection,
    CreateInitialScriptCommand,
    CreativeReplayQuery,
    CreativeTurnCommand,
    CreativeTurnResult,
    DomainError,
    LLMAttempt,
    Message,
    MessageRole,
    QuotaCheck,
    ScoringRequest,
    TrendRecommendation,
    TrendRecommendationCommand,
)
from app.domain.ports import ClockPort, ScriptRepositoryPort, SessionRepositoryPort
from app.services.scoring import PsychologyScorer
from app.services.usage import UsageMeter


def _derived_id(input_hash: str, kind: str) -> str:
    """从规范输入hash派生并发唯一的业务ID。"""
    return hashlib.sha256(f"{input_hash}:{kind}".encode()).hexdigest()[:32]


def _unified_diff(before: str, after: str) -> str:
    """生成LF统一diff正文，持久化仍沿用卡05字段。"""
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile="before",
            tofile="after",
            n=3,
            lineterm="\n",
        )
    )


def _attempt_tuples(attempts: Sequence[LLMAttempt]) -> tuple[tuple[int, int, float], ...]:
    """把脱敏回执转换为既有UsageMeter结算输入。"""
    return tuple(
        (item.input_tokens, item.output_tokens, item.estimated_cost)
        for item in attempts
        if item.provider_called
    )


class CreativeService:
    """编排首轮建档、生成前后CAS、用量终决和创作事务。"""

    def __init__(
        self,
        *,
        sessions: SessionRepositoryPort,
        scripts: ScriptRepositoryPort,
        trend_agent: TrendAdvisorAgent,
        coauthor_agent: ScriptCoauthorAgent,
        usage_meter: UsageMeter,
        clock: ClockPort,
        scorer: PsychologyScorer | None = None,
        conservative_failure_settlement: bool = False,
    ) -> None:
        """保存领域端口、两个Agent、计量服务、UTC时钟与可选卡06评分器。

        为什么scorer可选：卡11既有直接构造（无评分绑定）的测试与用法保持原语义；
        组合根在dev_stub模式必须传入评分器，方向确认才会绑定selected_scoring_run_id。

        为什么保守结算开关可选：真实Provider在返回回执前失败时无法排除已发送与计费，
        组合根在openai_compatible模式打开它；dev_stub的0成本语义保持不变。
        """
        self._sessions = sessions
        self._scripts = scripts
        self._trend = trend_agent
        self._coauthor = coauthor_agent
        self._usage = usage_meter
        self._clock = clock
        self._scorer = scorer
        self._conservative_failure_settlement = conservative_failure_settlement

    def recommend_trends(self, command: TrendRecommendationCommand) -> TrendRecommendation:
        """确保空正文INITIAL v1后生成并原子保存热点方向稿。

        Args:
            command: 会话主体、用户方向、可选分类与注入时钟。

        Returns:
            含真实PENDING提案的热点推荐。
        """
        session = self._sessions.get_owned(command.session_id, command.owner)
        if session is None:
            raise DomainError("not_found")
        script_id = command.script_id or _derived_id(command.session_id, "script")
        document = self._scripts.get_document_owned(script_id, command.owner)
        if document is None:
            version_id = _derived_id(command.session_id, "initial-version")
            try:
                created = self._scripts.create_initial(
                    CreateInitialScriptCommand(
                        script_id=script_id,
                        session_id=command.session_id,
                        owner=command.owner,
                        title=session.title,
                        version_id=version_id,
                        content="",
                        content_hash=hashlib.sha256(b"").hexdigest(),
                        created_at=command.now,
                    )
                )
                document = created.document
            except DomainError as error:
                if error.code != "script_already_exists":
                    raise
                document = self._scripts.get_document_owned(script_id, command.owner)
                if document is None:
                    raise DomainError("analysis_persistence_failed") from error
        if document.current_version_id is None:
            raise DomainError("analysis_persistence_failed")
        if (
            command.editor_version_id is not None
            and command.editor_version_id != document.current_version_id
        ):
            raise DomainError("proposal_version_conflict")
        prepared_command = command.model_copy(
            update={
                "script_id": script_id,
                "editor_version_id": document.current_version_id,
            }
        )
        context, payload, input_hash = self._trend._prepare(prepared_command)
        query = self._replay_query(
            "TREND_ADVISOR",
            input_hash,
            command.session_id,
            script_id,
            command.owner,
            document.current_version_id,
        )
        replay = self._scripts.get_creative_turn_replay(query)
        if replay is not None:
            return TrendRecommendation(
                session_id=command.session_id,
                window_start=context.window_start,
                window_end=context.window_end,
                input_hash=input_hash,
                candidates=context.categories[:3],
                assistant_text=replay.assistant_text,
                proposal=replay.proposal,
                replayed=True,
            )
        self._reserve(prepared_command.principal, input_hash, "TREND_ADVISOR", command.session_id)
        try:
            generated = self._trend._generate_prepared(
                prepared_command,
                context,
                payload,
                input_hash,
            )
        except Exception as error:
            self._finalize_failure(
                prepared_command.principal,
                input_hash,
                self._trend.last_generation,
            )
            if isinstance(error, DomainError):
                raise
            raise DomainError("analysis_generation_failed") from error
        generation = self._trend.last_generation
        if generation is None or not generation.attempts:
            self._usage.finalize_failure(
                prepared_command.principal,
                input_hash,
                provider_called=False,
            )
            raise DomainError("invalid_usage_input")
        try:
            persisted = self._scripts.append_creative_turn(
                AppendCreativeTurnCommand(
                    task_type="TREND_ADVISOR",
                    input_hash=input_hash,
                    user_message_id=query.user_message_id,
                    assistant_message_id=query.assistant_message_id,
                    proposal_id=query.proposal_id,
                    model_call_id=generation.attempts[-1].model_call_id,
                    session_id=command.session_id,
                    script_id=script_id,
                    owner=command.owner,
                    expected_current_version_id=document.current_version_id,
                    user_message=command.user_direction,
                    assistant_text=generated.assistant_text,
                    proposal_content=generated.proposal.content,
                    unified_diff=_unified_diff("", generated.proposal.content),
                    created_at=command.now,
                )
            )
        except DomainError:
            self._settle(prepared_command.principal, input_hash, generation.attempts)
            raise
        self._settle(prepared_command.principal, input_hash, generation.attempts)
        return generated.model_copy(
            update={"proposal": persisted.proposal, "replayed": persisted.replayed}
        )

    def confirm_direction(self, command: ConfirmDirectionCommand) -> ConfirmedDirection:
        """原子采纳指定方向稿后按结果正文评分并绑定同会话run。

        Args:
            command: 待采纳提案、预期版本与会话修订。

        Returns:
            采纳并（在已注入评分器时）绑定 `selected_scoring_run_id` 的确认方向。

        Raises:
            DomainError: 采纳失败沿用卡11错误；评分或绑定失败复用既有领域错误，
                绝不返回占位scoring id。
        """
        result = self._scripts.confirm_direction(command)
        if self._scorer is None:
            return result.direction
        # run id 只由方向稿输入hash派生，同一次确认重放得到同一id，保证幂等可复算。
        run_id = _derived_id(command.trend_input_hash, "scoring-run")
        try:
            scoring = self._scorer.score(
                ScoringRequest(
                    run_id=run_id,
                    session_id=command.session_id,
                    category_id=command.category_id,
                    content=result.resulting_version.content,
                )
            )
        except DomainError:
            raise
        except Exception as error:
            raise DomainError("scoring_persistence_failed") from error
        # confirm已把会话revision推进一，绑定必须用推进后的期望值，否则CAS失败。
        return self._sessions.bind_scoring_run(
            BindScoringRunCommand(
                session_id=command.session_id,
                owner=command.owner,
                scoring_run_id=scoring.run_id,
                expected_revision=command.expected_revision + 1,
            )
        )

    def coauthor(self, command: CreativeTurnCommand) -> CreativeTurnResult:
        """在已确认方向和同会话固定Top-3上生成并保存完整剧本。

        Args:
            command: 当前编辑器版本、用户消息和绑定评分运行。

        Returns:
            两消息与PENDING提案已原子落库的创作轮次。
        """
        if not command.message.strip() or len(command.message) > 4000:
            raise DomainError("invalid_analysis_payload")
        context = self._scripts.load_coauthor_context(
            CoauthorContextQuery(
                session_id=command.session_id,
                script_id=command.script_id,
                owner=command.owner,
                editor_version_id=command.editor_version_id,
                scoring_run_id=command.scoring_run_id,
            )
        )
        # 当前用户消息只进入内存Prompt；成功前不写chat_messages。
        prompt_context = context.model_copy(
            update={
                "recent_messages": (
                    *context.recent_messages,
                    Message(role=MessageRole.USER, content=command.message),
                )
            }
        )
        payload, input_hash = self._coauthor._prepare(prompt_context)
        query = self._replay_query(
            "SCRIPT_COAUTHOR",
            input_hash,
            command.session_id,
            command.script_id,
            command.owner,
            command.editor_version_id,
        )
        replay = self._scripts.get_creative_turn_replay(query)
        if replay is not None:
            return replay.model_copy(
                update={
                    "detected_user_edits": context.detected_user_edits,
                    "selected_psychology": context.scoring_result.top_items,
                }
            )
        self._reserve(command.principal, input_hash, "SCRIPT_COAUTHOR", command.session_id)
        try:
            generated = self._coauthor._generate_prepared(
                prompt_context,
                payload,
                input_hash,
            )
        except Exception as error:
            self._finalize_failure(
                command.principal,
                input_hash,
                self._coauthor.last_generation,
            )
            if isinstance(error, DomainError):
                raise
            raise DomainError("analysis_generation_failed") from error
        generation = self._coauthor.last_generation
        if generation is None or not generation.attempts:
            self._usage.finalize_failure(
                command.principal,
                input_hash,
                provider_called=False,
            )
            raise DomainError("invalid_usage_input")
        try:
            persisted = self._scripts.append_creative_turn(
                AppendCreativeTurnCommand(
                    task_type="SCRIPT_COAUTHOR",
                    input_hash=input_hash,
                    user_message_id=query.user_message_id,
                    assistant_message_id=query.assistant_message_id,
                    proposal_id=query.proposal_id,
                    model_call_id=generation.attempts[-1].model_call_id,
                    session_id=command.session_id,
                    script_id=command.script_id,
                    owner=command.owner,
                    expected_current_version_id=command.editor_version_id,
                    user_message=command.message,
                    assistant_text=generated.assistant_text,
                    proposal_content=generated.complete_script,
                    unified_diff=_unified_diff(
                        context.current_version.content,
                        generated.complete_script,
                    ),
                    created_at=self._clock.now(),
                )
            )
        except DomainError:
            self._settle(command.principal, input_hash, generation.attempts)
            raise
        self._settle(command.principal, input_hash, generation.attempts)
        return persisted.model_copy(
            update={
                "detected_user_edits": context.detected_user_edits,
                "selected_psychology": context.scoring_result.top_items,
                "evidence_case_ids": generated.evidence_case_ids,
            }
        )

    def _reserve(
        self,
        principal,
        request_id: str,
        task_type: str,
        session_id: str,
    ) -> None:  # type: ignore[no-untyped-def]
        """在Provider调用前按真实主体和会话原子预占。"""
        self._usage.reserve(
            QuotaCheck(
                principal=principal,
                request_id=request_id,
                task_type=task_type,
                estimated_tokens=0,
            ),
            session_id=session_id,
        )

    def _settle(self, principal, request_id: str, attempts: Sequence[LLMAttempt]) -> None:  # type: ignore[no-untyped-def]
        """汇总全部真实Provider attempts后终决用量。"""
        self._usage.settle(principal, request_id, _attempt_tuples(attempts))

    def _finalize_failure(self, principal, request_id: str, generation) -> None:  # type: ignore[no-untyped-def]
        """按是否调用Provider及可靠零消耗回执终决失败预占。"""
        attempts = () if generation is None else generation.attempts
        provider_called = any(item.provider_called for item in attempts)
        zero_proven = bool(attempts) and all(
            item.zero_consumption_proven for item in attempts if item.provider_called
        )
        if not attempts and self._conservative_failure_settlement:
            # 为什么：真实Provider可能在返回回执前就失败，此时无法排除已发送并被计费；
            # 直接release会把未知消耗冒充成零消耗（裁决§4.4）。保守结算只会在已知agent
            # 载荷非法这类发送前失败上多计一次，宁可多计也不谎报零成本。
            self._usage.finalize_failure(
                principal,
                request_id,
                provider_called=True,
                attempts=(),
                zero_consumption_proven=False,
            )
            return
        self._usage.finalize_failure(
            principal,
            request_id,
            provider_called=provider_called,
            attempts=_attempt_tuples(attempts),
            zero_consumption_proven=zero_proven,
        )

    @staticmethod
    def _replay_query(
        task_type: str,
        input_hash: str,
        session_id: str,
        script_id: str,
        owner,
        version_id: str,
    ) -> CreativeReplayQuery:  # type: ignore[no-untyped-def]
        """按hash派生同一轮次的消息和提案ID。"""
        return CreativeReplayQuery(
            task_type=task_type,
            input_hash=input_hash,
            session_id=session_id,
            script_id=script_id,
            owner=owner,
            expected_current_version_id=version_id,
            user_message_id=_derived_id(input_hash, "user-message"),
            assistant_message_id=_derived_id(input_hash, "assistant-message"),
            proposal_id=_derived_id(input_hash, "proposal"),
        )
