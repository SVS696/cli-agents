# cli-agents: короткая справка

1. Прочитай [SKILL.md](skills/cli-agents/SKILL.md), выбери самостоятельную работу,
   разовую консультацию или команду. Основные новые вызовы — Codex, Antigravity, Kimi.
2. Для команды используй один task_id/mailbox и продолжай нативные session_id.
   Инициирующий чат остаётся user_gateway при смене координатора.
3. Записывай существенные update/decision. Вопрос — ask, ответ — reply с reply_to.
   ack означает получение. Перед зависимым действием читай новые события.
4. Claim защищает участок/слот/сессию в кооперативном протоколе. Для продолжения
   сессии нужен её точный ID и отдельный захват. Проверяй фактическую занятость CLI.
5. Первое независимое ревью получает фиксированный read-set без чужих выводов;
   вызывающий пишет ответ в журнал за роль с правом только на чтение.
6. Кэш модели читается локально; качество, доступность и квоты имеют разные сроки.
   [Детали](skills/cli-agents/references/model-routing.md).

Прежние профили совместимости: `codex`, `codex-review`, `codex-review-uncommitted`, `codex-json`, `claude`, `claude-opus`, `claude-sonnet`, `claude-haiku`, `gemini`, `gemini-json`.
Рецепты обёрток: [cli-calls](skills/cli-agents/references/cli-calls.md).
