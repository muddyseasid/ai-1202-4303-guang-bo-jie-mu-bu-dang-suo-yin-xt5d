"""响应记录。记载查询序号与裁决，产生可对账的结果及操作证据。"""

from .replay import ReplayRequest, replay_ticket

__all__ = ['ReplayRequest', 'replay_ticket']
