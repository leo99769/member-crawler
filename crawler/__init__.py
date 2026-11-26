"""会员站资源采集器（个人学习 / 本地归档用途）。

模块划分：
    config     配置加载与校验
    logger     日志与结构化事件
    cleaner    文本、URL、时间清洗
    models     数据模型与状态常量
    ratelimit  令牌桶 + 请求间隔 + 冷却闸门
    robots     robots.txt 策略
    auth       登录态持久化与失效检测
    http_client 请求头模拟、重试、封禁识别
    parser     列表页 / 详情页容错解析
    storage    SQLite 入库（唯一索引、软删除）
    archive    原始 HTML 与媒体文件归档
    checkpoint 断点续爬状态
    scheduler  任务调度（全量 / 增量 / 分类 / 页码 / 补爬）
    reporter   进度与汇总报告
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
