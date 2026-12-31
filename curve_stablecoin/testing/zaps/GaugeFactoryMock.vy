# pragma version 0.4.3
"""
@title GaugeFactoryMock
@notice The gauge lookup of the Curve GaugeFactory that MigrationZapLend reads.
"""

get_gauge_from_lp_token: public(HashMap[address, address])


@external
def set_gauge(_lp_token: address, _gauge: address):
    self.get_gauge_from_lp_token[_lp_token] = _gauge
