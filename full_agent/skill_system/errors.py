class SkillError(Exception):
    """Skill 配置、选择或绑定错误。"""


class SkillManifestError(SkillError):
    """SKILL.md 内容或元数据无效。"""


class SkillRegistryError(SkillError):
    """技能注册、版本或内容摘要冲突。"""


class SkillPolicyError(SkillError):
    """技能请求的工具或权限超出当前执行边界。"""


class SkillOutputError(SkillError):
    """模型产物不符合技能声明的输出契约。"""
