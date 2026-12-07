"""Synthetic operation transport: no exchange SDK, network, or real secrets."""
from tests_fc.test_stepwise_entry import Venue, sample


def reader(spec):
    row=sample('99','100',depth='.01',asset=spec.asset_id) if spec.identity.deployment=='hyperliquid-mainnet-native' else sample('101','102',depth='.01',asset=spec.asset_id)
    row[1].observed_at=0
    return row


class Private(Venue):
    def __init__(self,vault,spec):
        super().__init__(spec.identity,reader(spec))
        self.spec=spec;self.authority=spec.authority();self.vault=vault;self.alive=False
        self.ticks=0
    def unlock(self,*a,**k):self.alive=True
    unlock_readonly=unlock
    unlock_operation=unlock
    def close(self):self.alive=False;self.authority.lock()
    async def registration(self):return True
    async def account_fees(self):raise AssertionError('fee reader forbidden')
    async def positions(self):return [dict(symbol='ETH',quantity='42'),dict(symbol='OTHER',quantity='5')]
    async def open_orders(self):return [dict(foreign=True)]
    async def order_status(self,c):
        self.ticks+=1
        return await super().order_status(c)
