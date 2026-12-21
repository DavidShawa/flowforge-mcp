"""Every word of the sign-in page, in both languages."""

from collections.abc import Mapping
from dataclasses import dataclass

from flowforge.signin.memory import WAIT


@dataclass(frozen=True)
class Words:
    language: str
    other_language: str
    title: str
    heading: str
    client: str
    unnamed_client: str
    return_address: str
    this_machine: str
    warning: str
    user: str
    password: str
    allow: str
    deny: str
    wrong: str
    wait: str
    busy: str
    expired_heading: str
    expired: str


ENGLISH = Words(
    language="en",
    other_language="中文",
    title="Sign in to Flowforge",
    heading="Let this client act for you?",
    client="Client",
    unnamed_client="A client that gave no name",
    return_address="Sends you back to",
    this_machine="a program on this computer",
    warning="The client chose its own name. If you did not just start this sign-in there, deny it. "
    "Once you allow it, it can do everything in Flowforge that you can.",
    user="User id",
    password="Password",
    allow="Sign in and allow",
    deny="Deny",
    wrong="The user id or the password is wrong.",
    wait=f"Too many wrong passwords. Wait {WAIT.seconds} seconds and try again.",
    busy="Flowforge is busy, so nothing was changed. Try again.",
    expired_heading="This sign-in request is no longer open",
    expired="Go back to the client and start the sign-in again.",
)

CHINESE = Words(
    language="zh-CN",
    other_language="English",
    title="登录 Flowforge",
    heading="允许这个客户端代表你操作吗？",
    client="客户端",
    unnamed_client="一个没有写名字的客户端",
    return_address="完成后跳回",
    this_machine="这台电脑上的程序",
    warning="名字是客户端自己写的。如果不是你刚刚在那里发起的登录，请拒绝。"
    "同意之后，你在 Flowforge 里能做的事，它都能做。",
    user="用户名",
    password="密码",
    allow="登录并同意",
    deny="拒绝",
    wrong="用户名或密码不对。",
    wait=f"输错的次数太多。请等 {WAIT.seconds} 秒再试。",
    busy="Flowforge 正忙，什么都没有改动。请再试一次。",
    expired_heading="这次登录请求已经失效",
    expired="请回到客户端，重新发起登录。",
)

LANGUAGES: Mapping[str, Words] = {words.language: words for words in (CHINESE, ENGLISH)}
