"""Explicit SoC generation commands, independent of project runs."""

from pathlib import Path

from fecompiler.cli.core.inputs import CommandInput, SocRegistersInput
from fecompiler.cli.core.records import failure_record
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.soc.registers import RegisterGenerationError, generate_registers


def registers(command_input: CommandInput, context: CommandContext) -> CommandResult:
    assert isinstance(command_input, SocRegistersInput)
    try:
        record = generate_registers(
            Path(command_input.source).expanduser(),
            command_input.top,
            Path(command_input.output).expanduser(),
        )
    except ValueError as error:
        return CommandResult.err([failure_record("invalid_register_input", error)], exit_code=2)
    except (OSError, RegisterGenerationError) as error:
        return CommandResult.err([failure_record("register_generation_failed", error)])
    return CommandResult.ok([record])
