"""Unit tests for core.topology_map.TopologyMap."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.topology_map import TopologyMap

REPO_ROOT = Path(__file__).resolve().parents[1]
TOPO_2NODE = REPO_ROOT / "containerlab" / "topo-2node.clab.yml"


# --------------------------------------------------------------------- #
# 2-node topology
# --------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def tm2() -> TopologyMap:
    return TopologyMap.from_clab_yaml(TOPO_2NODE)


def test_2node_backbone_symmetric(tm2: TopologyMap) -> None:
    assert tm2.port_between("pe1", "pe2") == "1/1/c1/1"
    assert tm2.port_between("pe2", "pe1") == "1/1/c1/1"


def test_2node_access_ports(tm2: TopologyMap) -> None:
    assert tm2.find_port("pe1", role="access") == "1/1/c2/1"
    assert tm2.find_port("pe2", role="access") == "1/1/c2/1"


def test_2node_backbone_role(tm2: TopologyMap) -> None:
    assert tm2.find_port("pe1", role="backbone") == "1/1/c1/1"


def test_2node_devices(tm2: TopologyMap) -> None:
    assert sorted(tm2.devices()) == ["client1", "client2", "pe1", "pe2"]


def test_2node_adjacency_entries(tm2: TopologyMap) -> None:
    # Spot check the shape of the adjacency dict.
    pe1_backbone = tm2.adjacency[("pe1", "1/1/c1/1")]
    assert pe1_backbone["neighbor"] == "pe2"
    assert pe1_backbone["neighbor_port"] == "1/1/c1/1"
    assert pe1_backbone["role"] == "backbone"

    pe1_access = tm2.adjacency[("pe1", "1/1/c2/1")]
    assert pe1_access["neighbor"] == "client1"
    assert pe1_access["neighbor_port"] == "eth1"
    assert pe1_access["role"] == "access"

    client1_uplink = tm2.adjacency[("client1", "eth1")]
    assert client1_uplink["role"] == "uplink"


# --------------------------------------------------------------------- #
# Error / miss cases
# --------------------------------------------------------------------- #


def test_port_between_missing_neighbor(tm2: TopologyMap) -> None:
    assert tm2.port_between("pe1", "ghost") is None


def test_find_port_unknown_device(tm2: TopologyMap) -> None:
    assert tm2.find_port("unknown-device", "backbone") is None
