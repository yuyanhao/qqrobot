import asyncio
from pathlib import Path
import time
from types import SimpleNamespace

from qqrobot.tasks.task_bot import TaskBot, ReplyContext
from qqrobot.tasks.task_store import TaskStore


def make_bot(tmp_path, run, timeout=1):
    bot = object.__new__(TaskBot)
    bot.store = TaskStore(tmp_path)
    bot.solver = SimpleNamespace(run=run)
    bot.settings = SimpleNamespace(job_timeout=timeout, active_delivery=False)
    bot.queue = asyncio.Queue(maxsize=5)
    bot.resource_lock = asyncio.Lock()
    bot.contexts = {}
    bot.running_task = bot.running_id = None
    return bot


async def stop_worker(worker):
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass


def test_single_worker_does_not_reuse_job_lock_as_local_lock():
    from contextlib import nullcontext
    from qqrobot.tasks.task_bot import solver_local_lock

    async def check():
        resource_lock = asyncio.Lock()
        local = solver_local_lock(SimpleNamespace(max_concurrent_solves=1), resource_lock)

        async def local_section():
            async with (local if local is not None else nullcontext()):
                return "done"

        # With one worker the job lock is held for the whole solve; the solver
        # must not try to take that same non-reentrant lock for rendering.
        async with resource_lock:
            assert await asyncio.wait_for(local_section(), 0.5) == "done"
        assert solver_local_lock(SimpleNamespace(max_concurrent_solves=2), resource_lock) is resource_lock

    asyncio.run(check())


def test_shutdown_cancels_running_solver_task(tmp_path):
    async def check():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def run(task):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        bot = make_bot(tmp_path, run, timeout=30)
        bot.worker_tasks, bot.worker_task, bot.cleanup_task = [], None, None
        bot.running_tasks = {}
        bot.cancel_requested = set()
        async def noop(*args, **kwargs):
            return True
        bot.media = SimpleNamespace(close=noop)
        bot.ai = SimpleNamespace(close=noop)
        bot._ensure_worker()

        task, _ = bot.store.create('u', 'm1', 'c2c', 'u', {'text': '慢题'})
        bot.queue.put_nowait(task['task_id'])
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(bot.shutdown(), 2)
        assert cancelled.is_set()

    asyncio.run(check())


def test_cancel_running_job_keeps_worker_alive(tmp_path):
    async def check():
        started = asyncio.Event()
        async def run(task):
            if task['request']['text'] == 'first':
                started.set()
                await asyncio.Event().wait()
            bot.store.update(task['task_id'], state='completed')
        bot = make_bot(tmp_path, run)
        first, _ = bot.store.create('u', 'm1', 'c2c', 'u', {'text': 'first'})
        second, _ = bot.store.create('u', 'm2', 'c2c', 'u', {'text': 'second'})
        for task in (first, second): bot.queue.put_nowait(task['task_id'])
        worker = asyncio.create_task(bot._worker())
        await asyncio.wait_for(started.wait(), 2)
        bot.store.update(first['task_id'], state='cancelled')
        bot.running_task.cancel()
        await asyncio.wait_for(bot.queue.join(), 2)
        assert not worker.done()
        assert bot.store.get(first['task_id'])['state'] == 'cancelled'
        assert bot.store.get(second['task_id'])['state'] == 'completed'
        await stop_worker(worker)
        bot.store.close()
    asyncio.run(check())


def test_overall_timeout_preserves_draft_for_new_query(tmp_path):
    async def check():
        async def run(task):
            path = bot.store.task_dir(task['task_id']) / 'draft.txt'
            path.write_text('已经完成的推导', encoding='utf-8')
            bot.store.update(task['task_id'], state='verifying', result={'text_path': str(path)})
            await asyncio.Event().wait()
        bot = make_bot(tmp_path, run, timeout=0.05)
        task, _ = bot.store.create('u', 'm1', 'c2c', 'u', {'text': '题目'})
        bot.queue.put_nowait(task['task_id'])
        worker = asyncio.create_task(bot._worker())
        await asyncio.wait_for(bot.queue.join(), 2)
        row = bot.store.get(task['task_id'])
        assert row['state'] == 'completed' and row['result']['answer_status'] == 'uncertain'
        assert row['delivery'] == 'awaiting_query'
        sent = []
        async def text(context, value): sent.append((context.message_id, value)); return True
        bot._text = text
        await bot._deliver(row, ReplyContext('c2c', 'u', 'u', 'new-query', time.time()), 'PDF')
        assert sent[0][0] == 'new-query' and '暂无 PDF' in sent[0][1]
        assert '已经完成的推导' in Path(row['result']['text_path']).read_text(encoding='utf-8')
        await stop_worker(worker)
        bot.store.close()
    asyncio.run(check())


def test_delivery_exception_does_not_stop_next_job(tmp_path):
    async def check():
        async def run(task): bot.store.update(task['task_id'], state='completed')
        bot = make_bot(tmp_path, run)
        async def broken_delivery(*args): raise OSError('synthetic file missing')
        bot._deliver = broken_delivery
        ids = []
        for number in range(2):
            task, _ = bot.store.create('u', f'm{number}', 'c2c', 'u', {'text': '题目'})
            tid = task['task_id']
            ids.append(tid)
            bot.contexts[tid] = ReplyContext('c2c', 'u', 'u', f'm{number}', time.time())
            bot.queue.put_nowait(tid)
        worker = asyncio.create_task(bot._worker())
        await asyncio.wait_for(bot.queue.join(), 2)
        assert not worker.done()
        assert all(bot.store.get(tid)['delivery'] == 'awaiting_query' for tid in ids)
        assert all(bot.store.get(tid)['state'] == 'completed' for tid in ids)
        await stop_worker(worker)
        bot.store.close()
    asyncio.run(check())


def test_restart_keeps_draft_without_recharging(tmp_path):
    store = TaskStore(tmp_path)
    task, _ = store.create('u', 'm', 'c2c', 'u', {'text': '题目'})
    path = store.task_dir(task['task_id']) / 'draft.txt'
    path.write_text('已保存的草稿', encoding='utf-8')
    store.update(task['task_id'], state='verifying', result={'text_path': str(path)})
    store.close()
    reopened = TaskStore(tmp_path)
    reopened.recover()
    row = reopened.get(task['task_id'], 'u')
    assert row['state'] == 'completed' and row['result']['answer_status'] == 'uncertain'
    assert path.read_text(encoding='utf-8') == '已保存的草稿'
    reopened.close()


def test_all_three_skills_are_loaded_into_solver_prompt():
    from qqrobot.core.skill_loader import load_solver_instructions
    text = load_solver_instructions()
    for name in ('math-solving', 'physics-solving', 'math-physics-plotting'):
        assert f'【{name} 教学规范】' in text
    assert '你没有文件读取工具' in text


def test_cancelling_running_task_does_not_send_duplicate_delivery(tmp_path):
    async def check():
        started = asyncio.Event()

        async def run(task):
            started.set()
            await asyncio.Event().wait()

        bot = make_bot(tmp_path, run)
        sent = []

        async def send_text(kind, target, text, msg_id=None, msg_seq=None):
            sent.append((msg_id, text))

        bot.media = SimpleNamespace(send_text=send_text)
        task, _ = bot.store.create('u', 'submit-msg', 'c2c', 'u', {'text': '题目'})
        tid = task['task_id']
        bot.contexts[tid] = ReplyContext('c2c', 'u', 'u', 'submit-msg', time.time())
        bot.queue.put_nowait(tid)
        worker = asyncio.create_task(bot._worker())
        await asyncio.wait_for(started.wait(), 2)
        await bot._cancel_task(ReplyContext('c2c', 'u', 'u', 'cancel-msg', time.time()), bot.store.get(tid))
        await asyncio.wait_for(bot.queue.join(), 2)
        assert sent == [('cancel-msg', f'已取消：{tid}。')]
        await stop_worker(worker)
        bot.store.close()

    asyncio.run(check())


def test_cancelling_queued_tasks_does_not_block_new_submissions(tmp_path):
    async def check():
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(task):
            if task['request']['text'] == 'running':
                started.set()
                await release.wait()
            bot.store.update(task['task_id'], state='completed')

        bot = make_bot(tmp_path, run)
        bot.queue = asyncio.Queue()
        bot.collection_lock = asyncio.Lock()
        bot.settings = SimpleNamespace(
            job_timeout=5, active_delivery=False, result_ttl=7, disk_limit_mb=512,
            max_queue=2, max_user_tasks=2, max_daily=50)
        sent = []

        async def send_text(kind, target, text, msg_id=None, msg_seq=None):
            sent.append(text)

        bot.media = SimpleNamespace(send_text=send_text)
        worker = asyncio.create_task(bot._worker())
        await bot._submit(ReplyContext('c2c', 'u', 'u', 'm1', time.time()), {'text': 'running'})
        await asyncio.wait_for(started.wait(), 2)
        await bot._submit(ReplyContext('c2c', 'u', 'u', 'm2', time.time()), {'text': 'queued'})
        second = bot.store.list_recent('u', limit=2)[0]
        await bot._cancel_task(ReplyContext('c2c', 'u', 'u', 'cancel-m2', time.time()), second)
        await bot._submit(ReplyContext('c2c', 'u', 'u', 'm3', time.time()), {'text': 'replacement'})
        replacement = bot.store.list_recent('u', limit=1)[0]
        assert replacement['state'] == 'queued'
        release.set()
        await asyncio.wait_for(bot.queue.join(), 2)
        assert bot.store.get(replacement['task_id'])['state'] == 'completed'
        await stop_worker(worker)
        bot.store.close()

    asyncio.run(check())


def test_load_solver_instructions_filters_by_domain():
    from qqrobot.core.skill_loader import load_solver_instructions

    math_prompt = load_solver_instructions("math")
    physics_prompt = load_solver_instructions("physics")
    full_prompt = load_solver_instructions()
    assert "math-solving 教学规范" in math_prompt and "physics-solving 教学规范" not in math_prompt
    assert "physics-solving 教学规范" in physics_prompt and "math-solving 教学规范" not in physics_prompt
    assert "math-solving 教学规范" in full_prompt and "physics-solving 教学规范" in full_prompt
    assert "math-physics-plotting 教学规范" in math_prompt and "math-physics-plotting 教学规范" in physics_prompt


def test_concurrent_workers_and_shutdown_cancel_targeted_task(tmp_path):
    async def check():
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()

        async def run(task):
            text = task["request"]["text"]
            if text == "first":
                first_started.set()
                await release_first.wait()
            elif text == "second":
                second_started.set()
                await release_second.wait()
            bot.store.update(task["task_id"], state="completed")

        bot = make_bot(tmp_path, run)
        bot.queue = asyncio.Queue()
        bot.collection_lock = asyncio.Lock()
        bot.cleanup_task = None
        bot.worker_tasks = []
        bot.running_tasks = {}
        bot.cancel_requested = set()
        bot.settings = SimpleNamespace(
            job_timeout=5, active_delivery=False, result_ttl=7, disk_limit_mb=512,
            max_queue=5, max_user_tasks=5, max_daily=50, max_concurrent_solves=2)

        async def noop(*args, **kwargs):
            return True

        bot.media = SimpleNamespace(send_text=noop, close=noop)
        bot.ai = SimpleNamespace(close=noop)
        bot._ensure_worker()
        assert len(bot.worker_tasks) == 2

        await bot._submit(ReplyContext("c2c", "u", "u", "m1", time.time()), {"text": "first"})
        await bot._submit(ReplyContext("c2c", "u", "u", "m2", time.time()), {"text": "second"})
        await asyncio.wait_for(asyncio.gather(first_started.wait(), second_started.wait()), 2)

        tasks = {row["request"]["text"]: row for row in bot.store.list_recent("u", limit=5)}
        await bot._cancel_task(ReplyContext("c2c", "u", "u", "cancel-1", time.time()), tasks["first"])
        release_second.set()
        await asyncio.wait_for(bot.queue.join(), 2)
        assert bot.store.get(tasks["first"]["task_id"])["state"] == "cancelled"
        assert bot.store.get(tasks["second"]["task_id"])["state"] == "completed"
        await bot.shutdown()
        assert all(worker.done() for worker in bot.worker_tasks)

    asyncio.run(check())
