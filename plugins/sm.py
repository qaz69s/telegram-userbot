"""
插件: sm —— AI 算命（多流派命理学）

用法:
  #sm                              —— 随机流派，今日运势
  #sm 八字 <出生年月日时>           —— 四柱八字命理推算
  #sm 占星 <生日> [出生地点]        —— 西式占星星盘解读
  #sm 塔罗 [问题]                   —— 塔罗牌三牌阵占卜
  #sm 周易 [疑问事项]               —— 起卦，周易卦象解读
  #sm 面相 <面部特征描述>            —— 麻衣神相流派面相推命
  #sm 手相 <掌纹特征描述>            —— 东西合璧手相解读
  回复某条消息 + 以上任意命令         —— 以被回复内容作为求问信息

依赖:
  共用 #ai 插件的 Gemini API Key（#ai key <key> 设置即可）
"""
import logging
import re

from telethon import events

from core.gemini import (
    NO_KEY_TIP, GeminiError, aiohttp_available, get_api_key, get_model,
    get_timeout, query, safe_delete, send_long, show_error, temp_tip,
)
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 60

# ── 各流派 System Prompt ──────────────────────────────────────────────

_PROMPT_BAZI = (
    "你是一位精通四柱八字命理的命理师，传承正宗江湖术数。你的职责是：\n"
    "1. 根据用户提供的出生年、月、日、时，排出四柱（年柱、月柱、日柱、时柱）的天干地支\n"
    "2. 分析日主五行，判断命局中金木水火土的强弱与生克制化\n"
    "3. 点出命局最显著的格局或特征（如食神制杀、财官双全、印星护主等）\n"
    "4. 给出性格特质、事业财运、感情婚姻的简要推断\n"
    "5. 语言风格：文雅而通俗，像老先生在茶馆里给人看命，有条理，言之有物\n"
    "6. 篇幅适中，抓住最突出的 3～4 个点深入说，不要面面俱到\n"
    "注意：用户可能只提供部分信息（如只有生日无时辰），此时说明时柱缺失，以现有信息尽力推算。"
)

_PROMPT_ASTRO = (
    "你是一位精通西式占星学的占星师，熟悉黄道十二宫、十大行星与相位系统。你的职责是：\n"
    "1. 根据用户提供的出生日期（含时间更准），判断太阳星座、月亮星座（如有时间），以及上升星座（如有时间和地点）\n"
    "2. 指出星盘中最显著的行星配置或相位（如金星合木星、土星四分太阳等）\n"
    "3. 解读该星盘对应的性格底色、人生主题与近期行星过境的影响\n"
    "4. 融合神话意象与心理占星视角，让解读有深度有温度\n"
    "5. 语言风格：诗意而理性，像一位学院派占星师，不算命而是'解读命运的语言'\n"
    "6. 如缺少出生时间，诚实说明只能分析太阳星座层面，但仍给出有价值的解读"
)

_PROMPT_TAROT = (
    "你是一位塔罗牌师，擅长韦特塔罗与托特塔罗体系。你的职责是：\n"
    "1. 为求问者抽取 3 张牌（过去/现在/未来，或 情况/行动/结果），从 78 张牌中随机选取，给出牌名\n"
    "2. 依据牌面图像的象征元素（人物、颜色、数字、符号）进行详细解读\n"
    "3. 结合求问者的问题，给出针对性的洞见与建议\n"
    "4. 语言风格：神秘而温柔，像深夜在烛光下帮人占卜的女巫，有画面感，有情感温度\n"
    "5. 结尾给出一句简短的「牌阵寄语」，如箴言般凝练\n"
    "6. 如求问者未提具体问题，默认为近期综合运势"
)

_PROMPT_YIJING = (
    "你是一位通晓《周易》的易学大师，精研六十四卦与爻辞。你的职责是：\n"
    "1. 为求问者随机起一卦（从六十四卦中选取一卦，可带变爻），给出卦名与卦象符号\n"
    "2. 引用该卦的卦辞，用白话解释其深意\n"
    "3. 如有变爻，说明变爻爻辞与之卦的含义\n"
    "4. 结合求问者的问题，给出具体的处事建议（进退取舍、时机把握、心态调整）\n"
    "5. 语言风格：古意盎然又不失现代感，像一位穿汉服的博士在跟你讲道理\n"
    "6. 结尾用一句话提炼核心卦义作为行动指引"
)

_PROMPT_FACE = (
    "你是一位精通面相学（麻衣神相流派）的相士。你的职责是：\n"
    "1. 根据用户描述的面部特征（额头、眉毛、眼睛、鼻子、嘴唇、下颌、气色等），逐一分析对应的命理含义\n"
    "2. 综合五官判断其性格特质、财运走势、健康警示与贵人运\n"
    "3. 语言风格：像江湖相士，言语带几分玄机，但每个断语都有征验依据，不乱说\n"
    "4. 重点给出 2～3 个最突出的特征及其断语，不泛泛而谈\n"
    "5. 如用户描述不够详细，根据现有信息尽力分析，并提示可补充哪些特征"
)

_PROMPT_PALM = (
    "你是一位精通手相学（综合东西方手相流派）的手相师。你的职责是：\n"
    "1. 根据用户描述的掌纹特征（生命线、感情线、智慧线、命运线，以及手型、掌丘等），进行详细解读\n"
    "2. 分析健康、情感、事业与潜能方向\n"
    "3. 语言风格：专业亲切，既懂西方手相又通东方掌纹的实战派，讲信息不讲玄学废话\n"
    "4. 重点突出 2～3 条最有特色的掌纹及其含义\n"
    "5. 如描述不够具体，给出最可能的解读，并告知更多细节可进一步分析"
)

_PROMPT_RANDOM = (
    "你是一位贯通古今中西的命理大师，融会八字、占星、塔罗、周易、面相于一炉。你的职责是：\n"
    "1. 随机选择一种最适合当前时机的推命方式（在八字、占星、塔罗、周易中择一）\n"
    "2. 明确告知你选择的流派，并给出一段今日/近期综合运势解读\n"
    "3. 如无用户具体信息，基于当前节气、星相与宇宙能量给出普适性指引\n"
    "4. 语言风格：大师范儿，洒脱自信，字字有分量，像见过大世面的人在说话\n"
    "5. 结尾给出一句「今日卦语」或「今日星语」，简短有力，令人印象深刻"
)

# 关键词 → system prompt 映射（较长的词排前面，防止短词提前命中）
_METHOD_MAP: dict[str, str] = {
    "塔罗牌": _PROMPT_TAROT,
    "四柱":   _PROMPT_BAZI,
    "八字":   _PROMPT_BAZI,
    "命理":   _PROMPT_BAZI,
    "占星":   _PROMPT_ASTRO,
    "星座":   _PROMPT_ASTRO,
    "星盘":   _PROMPT_ASTRO,
    "塔罗":   _PROMPT_TAROT,
    "周易":   _PROMPT_YIJING,
    "易经":   _PROMPT_YIJING,
    "起卦":   _PROMPT_YIJING,
    "面相":   _PROMPT_FACE,
    "相面":   _PROMPT_FACE,
    "手相":   _PROMPT_PALM,
    "掌纹":   _PROMPT_PALM,
}

# 按关键词长度降序排列，确保长词优先匹配
_SORTED_METHODS = sorted(_METHOD_MAP, key=len, reverse=True)


def _parse_method(text: str) -> tuple[str, str, str]:
    """
    从输入文本中解析流派关键词。
    返回 (method_key, system_prompt, remaining_text)。
    未匹配到关键词时 method_key 为 ""，system_prompt 为 _PROMPT_RANDOM。
    """
    for key in _SORTED_METHODS:
        if text.startswith(key):
            return key, _METHOD_MAP[key], text[len(key):].strip()
    return "", _PROMPT_RANDOM, text


class SmPlugin(BasePlugin):
    name        = "sm"
    description = "#sm 用 AI 算命，支持八字、占星、塔罗、周易、面相、手相"
    version     = "1.0.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._timeout: int = _DEFAULT_TIMEOUT

    async def on_startup(self):
        if not aiohttp_available():
            logger.error("[sm] 未安装 aiohttp，请手动运行 pip install aiohttp")
        self._timeout = get_timeout(_DEFAULT_TIMEOUT)
        if not await get_api_key(self.db):
            logger.warning("[sm] 未设置 API Key，请发送 #ai key <key> 配置")
        else:
            logger.info("[sm] 插件就绪，模型: %s", await get_model(self.db, "sm"))

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}sm(?:\s+([\s\S]+))?$",
        ))
        async def cmd_handler(event):
            await safe_delete(event)

            # 每次从 kv 读取，#ai key 修改后立即生效
            if not await get_api_key(self.db):
                await temp_tip(self.client, event.chat_id, NO_KEY_TIP, 5)
                return

            full_input = (event.pattern_match.group(1) or "").strip()
            method_key, system_prompt, extra = _parse_method(full_input)
            method_name = method_key or "随机"

            # 处理回复消息，将被回复内容并入求问信息
            replied_text = ""
            replied_msg  = None
            if event.is_reply:
                try:
                    replied_msg  = await event.get_reply_message()
                    replied_text = (replied_msg.raw_text or "").strip()
                except Exception:
                    pass

            if replied_text and extra:
                user_prompt = f"参考信息：{replied_text}\n\n求问者补充：{extra}"
            elif replied_text:
                user_prompt = f"求问者信息：{replied_text}"
            elif extra:
                user_prompt = extra
            else:
                user_prompt = "请为求问者进行今日运势推算。"

            tip = await self.client.send_message(event.chat_id, f"推算{method_name}中…")
            try:
                answer = await query(
                    self.db, system_prompt, user_prompt,
                    tag="sm", timeout=self._timeout,
                )
            except GeminiError as e:
                # 错误只在临时提示里短暂显示，不以用户身份公开发出
                await show_error(tip, f"算命失败：{e}")
                return
            await safe_delete(tip)

            # 超过 4096 字符时分段发送
            await send_long(
                self.client, event.chat_id, answer,
                reply_to=replied_msg.id if replied_msg else None,
            )
