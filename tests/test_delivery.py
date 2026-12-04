"""Check delivery gates without Docker, a running cluster, or credentials."""
import pytest

from tools.delivery_checks import verify_manifests
from tools.kind_local import Cluster


def test_named_clusters_have_distinct_local_state():
    first = Cluster('dev', 'smart-grid-kind-dev-first')
    second = Cluster('dev', 'smart-grid-kind-dev-second')
    assert first.directory.name == 'kind-dev-first'
    assert first.kubeconfig != second.kubeconfig
    assert Cluster('dev').directory.name == 'kind-dev'
    with pytest.raises(ValueError, match='Cluster name'):
        Cluster('dev', 'smart-grid-kind-dev-../other')


def test_reset_requires_exact_named_cluster_before_docker_access(monkeypatch):
    from tools.kind_local import main

    monkeypatch.setattr('sys.argv', ['kind_local', 'reset', '--name', 'smart-grid-kind-dev-first',
                                    '--confirm', 'smart-grid-kind-dev-second'])
    with pytest.raises(SystemExit, match='2'):
        main()


def test_manifest_rejects_floating_images_and_duplicate_resources(tmp_path):
    pytest.importorskip('yaml')
    path = tmp_path / 'render.yaml'
    resource = ('apiVersion: v1\nkind: Pod\nmetadata: {name: probe}\n'
                'spec: {containers: [{name: probe, image: example/probe:v1}]}\n')
    path.write_text(resource)
    verify_manifests(path)
    path.write_text(resource.replace(':v1}', ':latest}'))
    with pytest.raises(ValueError, match='Floating image'):
        verify_manifests(path)
    path.write_text(resource.replace(':v1}', '@sha256:abc}'))
    with pytest.raises(ValueError, match='Floating image'):
        verify_manifests(path)
    path.write_text(resource + '---\n' + resource)
    with pytest.raises(ValueError, match='Duplicate resource'):
        verify_manifests(path)
