"""Prepare current agent CLIs before a new environment enters its network guard."""
from pathlib import Path
import re
import tempfile

from .docker import DockerError


def latest_agent_image(docker, base_image):
    """Return a new image with freshly resolved npm latest releases of both CLIs."""
    # Configuration validates this too, but it is also interpolated into a
    # Dockerfile here. Keep whitespace and Dockerfile instructions out.
    if not isinstance(base_image, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@-]*', base_image):
        raise DockerError('The agent base image must be a Docker image reference.')
    with tempfile.TemporaryDirectory(prefix='acf-agent-image-') as temporary:
        root = Path(temporary)
        context = root / 'context'
        context.mkdir()
        (context / 'Dockerfile').write_text(
            f'FROM {base_image}\n'
            'USER root\n'
            'RUN npm install -g --prefer-online --no-audit --no-fund '
            '@openai/codex@latest @anthropic-ai/claude-code@latest '
            '&& codex --version && claude --version && npm cache clean --force\n'
        )
        # An uncached layer is required even when the base image is already
        # present: @latest in a cached RUN instruction would keep old versions.
        # Keep the result outside the build context, and never retag the base.
        image_id_path = root / 'image-id'
        docker.run('build', '--no-cache', '--iidfile', str(image_id_path), str(context), timeout=None)
        try:
            image_id = image_id_path.read_text().strip()
        except (OSError, UnicodeError):
            raise DockerError('The agent image build did not produce an image ID. Retry creating the environment.') from None
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
            raise DockerError('The agent image build returned an invalid image ID. Retry creating the environment.')
        return image_id
