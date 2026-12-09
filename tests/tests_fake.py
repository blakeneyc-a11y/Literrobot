"""Shared test doubles."""
from pylitterbot.enums import LitterBoxStatus as S


class FakeRobot:
    """Sticks with OTF until it has been powered on `fixes_needed` times."""
    name = "Test robot"
    is_online = True
    waste_drawer_level = 40
    cycle_count = 12
    cycle_capacity = 30
    clean_cycle_wait_time_minutes = 7
    night_light_mode_enabled = True
    panel_lock_enabled = False
    is_drawer_full_indicator_triggered = False
    cycles_after_drawer_full = 0

    def __init__(self, fixes_needed):
        self.status = S.OVER_TORQUE_FAULT
        self.fixes_needed = fixes_needed
        self.power_ons = 0
        self.cleans = 0

    @property
    def status_code(self):
        return self.status.value

    async def refresh(self):
        pass

    async def set_power_status(self, on):
        if not on:
            self.status = S.OFF
        else:
            self.power_ons += 1
            self.status = S.READY if self.power_ons >= self.fixes_needed else S.OVER_TORQUE_FAULT

    async def start_cleaning(self):
        self.cleans += 1
        self.status = S.CLEAN_CYCLE


async def nosleep(_):
    pass


