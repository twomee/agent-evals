"""Load CloudFormation templates in tests."""

from pathlib import Path

import yaml


class CloudFormationLoader(yaml.SafeLoader):
    """SafeLoader that tolerates CloudFormation short-form tags like !Ref and !GetAtt."""


def _construct_cfn_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {tag_suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {tag_suffix: loader.construct_sequence(node)}
    return {tag_suffix: loader.construct_mapping(node)}


CloudFormationLoader.add_multi_constructor("!", _construct_cfn_tag)


def load_template(path: Path) -> dict:
    return yaml.load(path.read_text(), Loader=CloudFormationLoader)  # noqa: S506 - SafeLoader subclass
