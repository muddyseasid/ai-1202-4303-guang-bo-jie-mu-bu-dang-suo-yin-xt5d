from pathlib import Path

from .primitives import decode


ROOT = Path(__file__).resolve().parents[2]
CONFIG = decode((ROOT / 'configs' / 'catalog.json').read_bytes())
MARKET = CONFIG['market']
TITLE = CONFIG['title']
COMMAND = 'find-recording'
FIELD_RULES = CONFIG['fields']
SAMPLE = ROOT / 'sample_data' / 'recording-manifest.json'
ROUTE = '/api/' + COMMAND

def sample_document():
    return decode(SAMPLE.read_bytes())


def replay_ticket(desk, payload, actor=None):
    """以编目员身份重放检索签的便捷入口（默认使用 demo 编目员身份）。"""
    from .desk import principal

    return desk.replay(payload, actor or principal('reader', 'replay'))


def replay(desk):
    from .desk import principal
    from .replay_receipt.service import stored

    plan = sample_document()
    role = principal('reader','replay')
    owner = f'{role.market}:{role.role}:{role.name}'
    staged = desk.stage(plan['feed'])
    first = desk.release({'batch':staged['batch'],'expected':0,'aliases':plan['aliases'],'at':plan['at']})
    initial_events = [desk.update(event) for event in plan['before']]
    live = desk.lookup(plan['normal'],role)
    # 状态未变时重放原签：排名、行与倒排计数应与原签一致。
    replay_unchanged = desk.replay(plan['normal'],role)
    for event in plan['after']:
        desk.update(event)
    degraded = desk.lookup({**plan['normal'],'request':'replay-degraded','at':plan['at']+90},role)
    # 原签头号音轨已停播：重放沿用原排名对账，不放行 desk-a。
    replay_degraded = desk.replay({'request':'replay-of-normal-degraded',
                                   'ticket':plan['normal']['request'],'at':plan['at']+90},role)
    revision = desk.stage(plan['delta'])
    next_edition = desk.release({'batch':revision['batch'],'expected':first['edition'],
                                 'aliases':plan['aliases_next'],'at':plan['at']+150})
    current = desk.lookup({**plan['normal'],'request':'replay-published','at':plan['at']+150},role)
    recovery = desk.restore({'expected':next_edition['edition'],'target':first['edition'],'at':plan['at']+220})
    restored = desk.lookup({**plan['normal'],'request':'replay-restored','at':plan['at']+220},role)
    # 切版并回滚后用同一原单号重放：原签单保持 edition 1 不动；
    # 此时早间档记录进入生效窗口（opens=at+12000），可作为补位音轨补入而不改变旧签对账口径。
    replay_restored = desk.replay({'request':'replay-of-normal-restored',
                                   'ticket':plan['normal']['request'],'at':plan['at']+12000},role)
    with desk.store.transaction() as sql:
        original_ticket = stored(sql, owner, plan['normal']['request'])
    return {'health':desk.health(),'initial_import':staged,'initial_release':first,'normal_signals':initial_events,
            'normal':live,'replay_unchanged':replay_unchanged,'degraded':degraded,
            'replay_degraded':replay_degraded,'delta_import':revision,'next_release':next_edition,
            'updated':current,'rollback':recovery,'restored':restored,'replay_restored':replay_restored,
            'original_ticket_after_replays': {'request':plan['normal']['request'],
                                              'edition':original_ticket['edition'],
                                              'rows': [row['key'] for row in original_ticket['result']['rows']]}}

