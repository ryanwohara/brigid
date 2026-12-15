"""Resilience tests for the IRC relay bot.

Guards against the crash where an abrupt TCP reset (ConnectionResetError from
readline) propagated out of listen()/gather and killed the whole process
instead of reconnecting, and against a disconnected relay target breaking the
source bot's read loop.
"""
import asyncio
import base64

import main


def make_bot():
    return main.IRCBot(
        server="irc.example.net",
        port=6697,
        nickname="brigid",
        channel="#test",
        network_identifier="X",
    )


class BoomReader:
    """A reader whose readline always simulates an abrupt server reset."""

    async def readline(self):
        raise ConnectionResetError(104, "Connection reset by peer")


def test_run_survives_reset_and_reconnects():
    bot = make_bot()
    connect_calls = {"n": 0}

    async def fake_connect():
        connect_calls["n"] += 1
        if connect_calls["n"] >= 3:
            raise KeyboardInterrupt  # stop the supervisor loop for the test
        bot.reader = BoomReader()

    async def fake_close():
        bot.reader = None
        bot.writer = None

    bot.connect = fake_connect
    bot.close = fake_close

    # Make backoff instant so the test doesn't actually wait.
    real_sleep = main.asyncio.sleep

    async def instant_sleep(_):
        return

    main.asyncio.sleep = instant_sleep
    try:
        try:
            asyncio.run(bot.run())
        except KeyboardInterrupt:
            pass  # our loop-stop signal, not a failure
    finally:
        main.asyncio.sleep = real_sleep

    # It reconnected repeatedly instead of crashing on the first reset.
    assert connect_calls["n"] >= 3, connect_calls


def test_send_message_no_writer_does_not_raise():
    bot = make_bot()
    bot.writer = None  # a relay target mid-reconnect
    asyncio.run(bot.send_message("hello"))  # must not raise


class BrokenWriter:
    def write(self, data):
        pass

    async def drain(self):
        raise ConnectionResetError(104, "Connection reset by peer")

    def close(self):
        pass

    async def wait_closed(self):
        pass


def test_send_message_broken_writer_does_not_raise():
    bot = make_bot()
    bot.writer = BrokenWriter()
    asyncio.run(bot.send_message("hello"))  # must not raise


async def serve(handler, scenario):
    """Run scenario(bot) against a real local TCP server driven by handler."""
    handlers = set()

    async def tracked(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            await handler(reader, writer)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(tracked, "127.0.0.1", 0)
    bot = make_bot()
    bot.server, bot.port = server.sockets[0].getsockname()[:2]
    bot.tls = False
    try:
        return await asyncio.wait_for(scenario(bot), 5)
    finally:
        await bot.close()
        for task in handlers:
            task.cancel()
        server.close()


def test_silent_link_times_out():
    received = []

    async def handler(reader, writer):
        while line := await reader.readline():  # reads, but never answers
            received.append(line.decode().strip())

    async def scenario(bot):
        bot.ping_interval = bot.ping_timeout = 0.05
        await bot.connect()
        try:
            await bot.listen()
        except OSError as e:
            return e

    error = asyncio.run(serve(handler, scenario))
    assert "ping timeout" in str(error).lower(), error
    assert any(line.startswith("PING ") for line in received), received


def test_quiet_but_alive_link_stays_up():
    pings = []

    async def handler(reader, writer):
        while line := await reader.readline():
            if line.startswith(b"PING "):
                pings.append(line)
                writer.write(b":srv PONG srv " + line.split()[1] + b"\r\n")
                if len(pings) == 4:
                    return  # clean close ends listen()

    async def scenario(bot):
        bot.ping_interval = 0.05
        bot.ping_timeout = 1
        await bot.connect()
        await bot.listen()  # must not raise

    asyncio.run(serve(handler, scenario))
    assert len(pings) == 4


def run_sessions(outcomes):
    """Run the supervisor over sessions (True = registered); return its sleeps."""
    bot = make_bot()
    remaining = list(outcomes)
    sleeps = []

    async def fake_connect():
        if not remaining:
            raise KeyboardInterrupt

    async def fake_listen():
        bot.registered = remaining.pop(0)

    async def fake_sleep(delay):
        sleeps.append(delay)

    bot.connect, bot.listen = fake_connect, fake_listen
    real_sleep = main.asyncio.sleep
    main.asyncio.sleep = fake_sleep
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        pass
    finally:
        main.asyncio.sleep = real_sleep
    return sleeps


def test_backoff_doubles_to_cap():
    assert run_sessions([False] * 11) == [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300]


def test_backoff_resets_before_sleeping_after_healthy_session():
    assert run_sessions([False, False, False, True, False]) == [1, 2, 4, 1, 2]


def test_nick_in_use_falls_back_then_reclaims():
    received = []

    async def handler(reader, writer):
        attempts = 0
        while line := await reader.readline():
            line = line.decode().strip()
            received.append(line)
            if line == "NICK brigid":
                attempts += 1
                if attempts == 1:
                    writer.write(b":srv 433 * brigid :Nickname is already in use\r\n")
                elif attempts == 2:  # ghost is still there on the first reclaim
                    writer.write(b":srv 433 brigid_ brigid :Nickname is already in use\r\n")
                else:
                    writer.write(b":brigid_!b@host NICK :brigid\r\n")
                    await asyncio.sleep(0.1)
                    return
            elif line == "NICK brigid_":
                writer.write(b":srv 001 brigid_ :Welcome\r\n")
            elif line.startswith("PING "):
                writer.write(b":srv PONG srv x\r\n")

    async def scenario(bot):
        bot.ping_interval = bot.nick_retry_interval = 0.05
        await bot.connect()
        await bot.listen()
        return bot

    bot = asyncio.run(serve(handler, scenario))
    assert received.count("NICK brigid_") == 1, received
    assert "MODE brigid_ +B" in received, received
    assert "JOIN #test" in received, received
    assert received.count("NICK brigid") == 3, received
    assert bot.current_nick == bot.nickname == "brigid"


def test_sasl_uses_configured_account_when_nick_in_use():
    bot = make_bot()
    bot.nickserv_password = "pw"
    bot.current_nick = "brigid_"
    sent = []

    class Writer:
        def write(self, data):
            sent.append(data)

        async def drain(self):
            pass

    bot.writer = Writer()
    asyncio.run(bot.send_sasl_credentials())
    token = sent[0].split()[1]
    assert base64.b64decode(token) == b"\0brigid\0pw"


def test_invalid_utf8_is_relayed_once_not_replaced_by_previous_line():
    relayed = []

    class Target:
        async def send_message(self, message):
            relayed.append(message)

    async def handler(reader, writer):
        writer.write(b":srv NOTICE * :caf\xe9\r\n")  # bad bytes on the first line
        writer.write(b":al!a@host PRIVMSG #test :first\r\n")
        writer.write(b":al!a@host PRIVMSG #test :caf\xe9\r\n")
        await writer.drain()
        await asyncio.sleep(0.1)

    async def scenario(bot):
        bot.relay_bots = [Target()]
        await bot.connect()
        await bot.listen()

    asyncio.run(serve(handler, scenario))
    assert [m.split("> ")[1] for m in relayed] == ["first", "caf\ufffd"], relayed


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("All resilience tests passed.")
