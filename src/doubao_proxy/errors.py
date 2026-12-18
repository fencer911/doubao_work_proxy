"""Doubao 适配器错误类型。"""
from __future__ import annotations

class DoubaoError(RuntimeError):
    pass


class DoubaoTimeoutError(DoubaoError):
    pass


class OriginalMediaPending(DoubaoError):
    """无水印交付要的原始资源身份还没出现（不是错误，通常再等几秒就有）。

    适配器把「首个媒体 URL」当成完成信号时，产物身份（creation/vid）往往
    要等视频真正落库才写入链路；判定为 pending 才能继续轮询而不是提前判死。
    """


class DoubaoBusyError(DoubaoError):
    pass


class DoubaoToolError(DoubaoError):
    pass


class DoubaoUpstreamError(DoubaoError):
    """上游（豆包侧）自身出问题：网络不通、5xx、IM 链路查询失败等。

    这类错误跟请求参数无关，换一台账号/重试就可能成功。适配器统一回 502，
    网关据此走「换号重试」，不要当成客户端的 400 直接判死。
    """

    code = "upstream_error"

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        upstream_status: str = "",
        text: str = "",
    ) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.upstream_status = str(upstream_status or "")
        # 可选原文：账号侧开关缺失时把端侧原话带给网关，失败记录里能直接看到
        # 「要打开哪个设置」，不用再翻适配器日志。
        self.text = str(text or "")


class DoubaoChainError(DoubaoUpstreamError):
    """`/im/chain/single` 返回业务错误码（712010703 调用下游服务器失败、
    712017001 数据不存在 等）：会话在该账号上读不出来，换号重试通常能出片。"""

    code = "chain_unavailable"


class DoubaoMediaNoDeliveryError(DoubaoUpstreamError):
    """general task 已经 FINISH（心跳 status=2），但链路里始终没有产物。

    这是「这一跳确定不会出片」的结构化信号，不需要靠正文措辞猜：任务结束 +
    无媒体就是终态。继续按剩余预算轮询只会白等（线上实测 FINISH 之后又跑了
    593 次链路轮询才报 504）。回 502 + `media_not_delivered`，让网关换号重试。
    """

    code = "media_not_delivered"


class DoubaoTransportError(DoubaoUpstreamError):
    """连接豆包失败（DNS/连接重置/超时）或上游 5xx。"""

    code = "upstream_unavailable"


class DoubaoAccountNotConfiguredError(DoubaoError):
    """本账号的适配器配置不完整（缺 msToken / User-Agent / BDMS aid 等）。

    与普通 400 的区别：不是调用方参数写错，而是**这台账号**跑不起来（换号就能出片）。
    适配器回 503 + code=account_not_configured，网关据此换号并把该号记进调度健康度，
    不再把「你的参数有问题」回给客户端。
    """

    code = "account_not_configured"


class DoubaoMediaRefusalError(DoubaoError):
    """端侧明确拒绝生成：不产出 media、不起 general task，正文即终态。

    text 保留**完整正文**，供网关写进失败任务记录的「拒绝正文」列；
    snippet 只保留命中特征的那一小句，用于错误消息与日志。
    """

    def __init__(self, message: str, *, text: str = "", snippet: str = "") -> None:
        super().__init__(message)
        self.text = str(text or "")
        self.snippet = str(snippet or "")

