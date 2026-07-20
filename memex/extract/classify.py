"""
MEMEX2.0 域分类器（规则版）

从 memex_engine._compile_classifiers + _classify_domain_fast 移植，
按关键词词频判定文档主权域：SCIENCE / HUMANITIES / NOTEBOOK。

供 index 层在索引文档时分配 collection 使用，算法与现有引擎一致，
保证新旧文档落在同一 collection 体系（MEMEX_SCIENCE/HUMANITIES/NOTEBOOK）。
"""

from __future__ import annotations

import re
from typing import Dict, Any

_RE_SCIENCE = re.compile(
    r"abstract|method|results|doi|figure|western\s*blot|"
    r"immunohistochemistry|p\s*value|protein|cell|mouse|rna|dna|"
    r"实验|方法|结果|论文|细胞|蛋白|免疫|统计|基因|突变|表达|"
    r"分子|原子|化学|反应|催化|合成|代谢|通路|信号|"
    r"量子|纠缠|退相干|叠加|波函数|薛定谔|海森堡|狄拉克|"
    r"相对论|引力|黑洞|暗物质|粒子|光子|电子|质子|中子|"
    r"电磁|热力学|熵|能量|动量|角动量|自旋|"
    r"算法|复杂度|图灵|np\s*hard|递归|迭代|收敛|优化|"
    r"神经网络|深度学习|机器学习|数据集|模型|训练|推理|"
    r"数据库|索引|查询|事务|并发|分布式|微服务|api|"
    r"protocol|api|sdk|框架|库|接口|实现|架构|设计模式|"
    r"性能|延迟|吞吐|并发|负载均衡|缓存|消息队列",
    re.IGNORECASE,
)

_RE_NOTEBOOK = re.compile(
    r"todo|protocol|笔记|草稿|碎碎念|预算|决算|记录|recipe|log|"
    r"我的|今天|昨天|明天|计划|总结|反思|感受|心情",
    re.IGNORECASE,
)

_RE_HUMANITIES = re.compile(
    r"小说|哲学|文学|历史|poem|novel|literature|philosoph|poetry|"
    r"诗歌|散文|戏剧|悲剧|喜剧|讽刺|隐喻|象征|叙事|"
    r"康德|齐泽克|黑塞|黑格尔|尼采|马克思|恩格斯|陀思妥耶夫斯基|"
    r"福柯|德里达|海德格尔|胡塞尔|萨特|加缪|卡夫卡|博尔赫斯|"
    r"但丁|歌德|莎士比亚|托尔斯泰|雨果|巴尔扎克|狄更斯|"
    r"柏拉图|亚里士多德|笛卡尔|休谟|洛克|卢梭|叔本华|斯宾诺莎|"
    r"莱布尼茨|培根|帕斯卡|孟德斯鸠|伏尔泰|狄德罗|"
    r"涂尔干|韦伯|布尔迪厄|哈贝马斯|福山|亨廷顿|罗尔斯|阿伦特|"
    r"本雅明|阿多诺|马尔库塞|拉康|阿尔都塞|巴特|德勒兹|利奥塔|鲍德里亚|"
    r"维特根斯坦|罗素|波普尔|库恩|费耶阿本德|"
    r"西游记|红楼梦|三国演义|水浒传|诗经|楚辞|论语|孟子|道德经|庄子|"
    r"孙悟空|唐僧|猪八戒|沙僧|贾宝玉|林黛玉|诸葛亮|刘备|曹操|"
    r"李白|杜甫|苏轼|辛弃疾|李清照|王维|白居易|陆游|"
    r"鲁迅|郭沫若|茅盾|巴金|老舍|曹禺|沈从文|张爱玲|"
    r"荷马|奥德赛|伊利亚特|神曲|堂吉诃德|浮士德|战争与和平|"
    r"悲惨世界|巴黎圣母院|基督山伯爵|三个火枪手|"
    r"海明威|福克纳|马尔克斯|博尔赫斯|卡尔维诺|艾柯|"
    r"存在主义|现象学|解构|后现代|结构主义|符号学|精神分析|辩证法|唯物|唯心|"
    r"意识形态|异化|物化|权力|话语|主体性|他者|差异|重复|欲望机器|"
    r"性格|主题|情节|人物|形象|风格|写作|创作|艺术|美学",
    re.IGNORECASE,
)


def classify_domain_fast(full_text: str, file_name: str = "") -> Dict[str, Any]:
    """关键词词频域分类，与 memex_engine._classify_domain_fast 等价。

    Returns:
        {"primary_domain": "SCIENCE"|"HUMANITIES"|"NOTEBOOK", "paradigm": "HEU"}
    """
    sample = f"{file_name}\n{full_text[:8000]}".lower()
    scores = {
        "SCIENCE": len(_RE_SCIENCE.findall(sample)),
        "NOTEBOOK": len(_RE_NOTEBOOK.findall(sample)),
        "HUMANITIES": len(_RE_HUMANITIES.findall(sample)),
    }
    domain = max(scores, key=scores.get)
    if scores[domain] == 0:
        domain = "HUMANITIES" if len(full_text) > 100000 else "NOTEBOOK"
    return {"primary_domain": domain, "paradigm": "HEU"}


__all__ = ["classify_domain_fast"]
