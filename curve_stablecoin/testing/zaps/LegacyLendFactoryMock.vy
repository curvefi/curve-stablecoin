# pragma version 0.4.3
"""
@title LegacyLendFactoryMock
@notice The market getters of the V1 OneWayLendingFactory that MigrationZapLend reads.
"""

controllers: public(DynArray[address, 8])
vaults: public(DynArray[address, 8])
gauges: public(DynArray[address, 8])
borrowed_tokens: public(DynArray[address, 8])
collateral_tokens: public(DynArray[address, 8])


@external
def add_market(
    _controller: address,
    _vault: address,
    _gauge: address,
    _borrowed_token: address,
    _collateral_token: address,
):
    self.controllers.append(_controller)
    self.vaults.append(_vault)
    self.gauges.append(_gauge)
    self.borrowed_tokens.append(_borrowed_token)
    self.collateral_tokens.append(_collateral_token)
