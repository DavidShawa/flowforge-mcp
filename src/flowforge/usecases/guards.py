"""Checks that several use cases share: who may see what, and which arguments make sense."""

from collections.abc import Iterable, Mapping

from flowforge.core.definition import ValidatedDefinition
from flowforge.core.directory import Directory, Principal, Role, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import InstanceId, TaskId
from flowforge.core.validation import validate
from flowforge.store import (
    InstanceRecord,
    LockedInstance,
    LockedProcess,
    ProcessRecord,
    Tx,
    VersionRecord,
    instance_of_task,
    is_visible,
    load_directory,
    load_instance,
    load_process,
    lock_instance,
    lock_instance_of_task,
    lock_process,
    no_instance,
    no_task,
    process_names,
    version_numbers,
)


def viewer_of(principal: Principal) -> UserId | None:
    """Whose requests to look at. None for an admin, who sees every request."""
    return None if Role.ADMIN in principal.roles else principal.user_id


def check_instance_visible(tx: Tx, principal: Principal, instance_id: str) -> InstanceId:
    """NOT_FOUND for anyone who may not see it, so ids cannot be probed."""
    if not is_visible(tx, InstanceId(instance_id), viewer_of(principal)):
        raise no_instance(instance_id)
    return InstanceId(instance_id)


def visible_instance(tx: Tx, principal: Principal, instance_id: str) -> InstanceRecord:
    return load_instance(tx, check_instance_visible(tx, principal, instance_id))


def check_task_visible(tx: Tx, principal: Principal, task_id: TaskId) -> InstanceId:
    """Like check_instance_visible. The numbers of tasks can be guessed as easily."""
    instance_id = instance_of_task(tx, task_id)
    if not is_visible(tx, instance_id, viewer_of(principal)):
        raise no_task(task_id)
    return instance_id


def instance_with_task(tx: Tx, principal: Principal, task_id: TaskId) -> InstanceRecord:
    return load_instance(tx, check_task_visible(tx, principal, task_id))


def instance_to_change(tx: Tx, principal: Principal, instance_id: str) -> LockedInstance:
    """As visible_instance, for whoever changes it."""
    locked = lock_instance(tx, instance_id)
    check_instance_visible(tx, principal, instance_id)
    return locked


def instance_with_task_to_change(
    tx: Tx, principal: Principal, task_id: TaskId
) -> LockedInstance | InstanceRecord:
    """As instance_with_task, for whoever changes it. Without the lock only when the task was
    decided meanwhile, and then the engine refuses every command on it."""
    found = lock_instance_of_task(tx, task_id)
    if not is_visible(tx, found.state.id, viewer_of(principal)):
        raise no_task(task_id)
    return found


def sees_drafts(principal: Principal) -> bool:
    return Role.ADMIN in principal.roles


def visible_processes(tx: Tx, principal: Principal) -> dict[str, str]:
    """Names by key. A process that has only a draft is there for those who see drafts."""
    return process_names(tx, unpublished=sees_drafts(principal))


def visible_versions(tx: Tx, principal: Principal, key: str) -> list[int]:
    """The numbers, newest first, of a process that the caller can see."""
    return version_numbers(tx, key, draft=sees_drafts(principal))


def visible_process(tx: Tx, principal: Principal, key: str) -> ProcessRecord:
    check_process_visible(tx, principal, key)
    return load_process(tx, key)


def process_to_change(tx: Tx, principal: Principal, key: str) -> LockedProcess:
    """As visible_process, for whoever changes its versions."""
    locked = lock_process(tx, key)
    if locked is None or not (locked.current or sees_drafts(principal)):
        known = visible_processes(tx, principal)
        known.pop(key, None)  # created since the look for the lock
        raise _no_process(key, known)
    return locked


def check_process_visible(tx: Tx, principal: Principal, key: str) -> None:
    known = visible_processes(tx, principal)
    if key not in known:
        raise _no_process(key, known)


def _no_process(key: str, known: Mapping[str, str]) -> DomainError:
    """NOT_FOUND lists what the caller can see. For anyone but an admin, a process that has only a
    draft is not in that list, so it cannot be told from one that does not exist."""
    hint = f"The known keys are: {', '.join(known)}." if known else "None is published yet."
    return DomainError(
        ErrorCode.NOT_FOUND,
        f"No process with key '{key}'. {hint}",
        {"known_processes": [{"key": k, "name": name} for k, name in known.items()]},
    )


def check_version_visible(tx: Tx, principal: Principal, process_key: str, version_no: str) -> int:
    """The number is a text, as it is in a URI. One that is no number is one that does not exist."""
    check_process_visible(tx, principal, process_key)
    numbers = {str(number): number for number in visible_versions(tx, principal, process_key)}
    if version_no not in numbers:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"Process '{process_key}' has no version '{version_no}' that you can see. The newest "
            f"one is {next(iter(numbers))}.",
        )
    return numbers[version_no]


def check_inbox_visible(tx: Tx, principal: Principal, user_id: str) -> Principal:
    """The user whose inbox it is. Only they and admins may see it."""
    directory = load_directory(tx)
    if viewer_of(principal) not in (None, user_id) or user_id not in directory.users:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"No inbox of a user '{user_id}' that you can see. Your own is "
            f"flowforge://users/{principal.user_id}/inbox. The tool list_pending_approvals has the "
            "same.",
        )
    return directory.principal(UserId(user_id))


def nothing_published(key: str) -> DomainError:
    return DomainError(
        ErrorCode.INVALID_STATE,
        f"Process '{key}' has no published version. Publish its draft with publish_process first.",
    )


def check_draft(draft: VersionRecord, directory: Directory) -> ValidatedDefinition:
    """The draft, ready to run or to publish. VALIDATION_FAILED carries `details.issues`."""
    result = validate(draft.definition, directory)
    if isinstance(result, ValidatedDefinition):
        return result
    raise DomainError(
        ErrorCode.VALIDATION_FAILED,
        f"The draft of '{draft.process_key}' has {len(result)} issue(s) to fix first.",
        {"issues": [issue.model_dump(mode="json") for issue in result]},
    )


def check_choice(argument: str, value: str | None, allowed: Iterable[str]) -> None:
    """Checked here and not by the SDK, whose refusal has neither an envelope nor an audit row."""
    if value is not None and value not in allowed:
        raise invalid_argument(
            argument, f"{argument} cannot be '{value}'. Use one of these: {', '.join(allowed)}."
        )


def check_limit(limit: int, most: int) -> None:
    if not 1 <= limit <= most:
        raise invalid_argument("limit", f"limit has to be from 1 to {most}, and {limit} is not.")


def how_to_continue(last: str, limit: int, most: int) -> str:
    """For the note of a list that has more after `last`."""
    text = f'To see the next ones, call this again with the same arguments and after "{last}".'
    if limit < most:
        text += f" To get more at once, raise limit, which can be up to {most}."
    return text


def invalid_argument(argument: str, message: str, **details: str) -> DomainError:
    issues = [{"path": argument, "message": message}]
    return DomainError(ErrorCode.INVALID_INPUT, message, {"issues": issues} | details)
