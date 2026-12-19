"""Leaf utilities: task scopes, the clock, waiters, signals, rate limiting

Nothing here depends on the rest of aioslsk. This is also the only place
where the library may use the loop's clock, ``asyncio.sleep`` or
``asyncio.create_task``
"""
