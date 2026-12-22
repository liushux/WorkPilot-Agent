"""
Progressive Skills 注册与按需披露加载器（Anthropic Agent Skills 规范）：
- 启动阶段仅暴露每个技能的 name / title / description / triggers（极低 Token 占空比）
- 仅当当前任务命中某场景时，Agent 才按需调用 load_skill(name) 拉取完整方法论与交付规范
"""
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml

from src.config import SKILLS_DIR


class SkillRegistry:
    def __init__(self, skills_dir: Optional[Path] = None):
        self.skills_dir = Path(skills_dir or SKILLS_DIR)
        self._skills: Dict[str, Dict[str, Any]] = {}
        self.reload()

    def reload(self) -> List[Dict[str, Any]]:
        self._skills.clear()
        if not self.skills_dir.exists():
            return []
        for md_path in sorted(self.skills_dir.glob("*/SKILL.md")):
            raw = md_path.read_text(encoding="utf-8")
            meta, body = self._parse_frontmatter(raw)
            name = str(meta.get("name") or md_path.parent.name).strip()
            self._skills[name] = {
                "name": name,
                "title": str(meta.get("title") or name).strip(),
                "description": str(meta.get("description") or "").strip(),
                "triggers": list(meta.get("triggers") or []),
                "path": str(md_path),
                "body": body.strip(),
            }
        return self.list_summaries()

    @staticmethod
    def _parse_frontmatter(raw: str):
        if raw.startswith("---"):
            parts = raw.split("---", 2)
            if len(parts) >= 3:
                try:
                    meta = yaml.safe_load(parts[1]) or {}
                    return meta, parts[2]
                except Exception:
                    pass
        return {}, raw

    def list_summaries(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": s["name"],
                "title": s["title"],
                "description": s["description"],
                "triggers": s["triggers"],
            }
            for s in self._skills.values()
        ]

    def get_skill_body(self, name: str) -> str:
        key = (name or "").strip()
        if key not in self._skills:
            avail = ", ".join(self._skills.keys())
            raise ValueError(f"未找到技能 '{key}'，可用技能：{avail}")
        s = self._skills[key]
        return f"# Skill: {s['title']} ({s['name']})\n\n{s['body']}"

    def render_index_for_prompt(self) -> str:
        if not self._skills:
            return "（当前未配置外部技能）"
        lines = []
        for s in self._skills.values():
            trig = "、".join(s["triggers"][:6])
            lines.append(f"- `{s['name']}`（{s['title']}）：{s['description']}（典型关键词：{trig}）")
        return "\n".join(lines)
