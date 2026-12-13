import re

from .models import SkillMatch, SkillSummary


_WORD = re.compile(r"[a-z0-9_]+")
_CJK = re.compile(r"[\u3400-\u9fff]+")


def _tokens(text: str) -> set[str]:
    lowered = text.casefold()
    result = set(_WORD.findall(lowered))
    for value in _CJK.findall(lowered):
        if len(value) <= 4:
            result.add(value)
        result.update(value[index:index + 2] for index in range(len(value) - 1))
    return result


class RuleSkillSelector:
    """确定性选择器：匹配触发词、名称、标签和描述，不调用模型。"""

    def select(self, task: str, summaries: list[SkillSummary], *, limit: int = 3,
               min_score: int = 1) -> list[SkillMatch]:
        if not isinstance(task, str) or not task.strip():
            raise ValueError("技能选择必须提供非空任务描述")
        if type(limit) is not int or limit < 1:
            raise ValueError("技能候选数量必须为正整数")
        normalized = task.casefold()
        task_tokens = _tokens(task)
        matches = []
        for summary in summaries:
            score = 0
            reasons = []
            for trigger in summary.triggers:
                if trigger.casefold() in normalized:
                    score += 12
                    reasons.append("trigger:" + trigger)
            name_tokens = _tokens(summary.ref.name.replace("-", " ").replace("_", " "))
            for token in name_tokens & task_tokens:
                score += 8
                reasons.append("name:" + token)
            for tag in summary.tags:
                if tag.casefold() in task_tokens:
                    score += 4
                    reasons.append("tag:" + tag)
            description_overlap = _tokens(summary.description) & task_tokens
            if description_overlap:
                score += min(3, len(description_overlap))
                reasons.extend("description:" + token for token in sorted(description_overlap))
            if score >= min_score:
                matches.append((summary, score, tuple(sorted(set(reasons)))))
        matches.sort(key=lambda item: (-item[1], item[0].ref.name))
        return [
            SkillMatch(summary=summary, score=score, reasons=reasons)
            for summary, score, reasons in matches[:limit]
        ]
