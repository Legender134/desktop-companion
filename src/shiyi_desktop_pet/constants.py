from .models import ActionId


KEY_TO_ACTION = {
    1: ActionId.IDLE,
    2: ActionId.RUN_RIGHT,
    3: ActionId.RUN_LEFT,
    4: ActionId.WAVE,
    5: ActionId.JUMP,
    6: ActionId.BELLY_FLOP,
    7: ActionId.EXPECT,
    8: ActionId.PATROL,
    9: ActionId.CURIOUS,
    0: ActionId.RANDOM,
}
