#!/bin/bash
# Flushes all Redis data (cache, sessions, live vehicle locations).
# Everything repopulates on its own: cache/sessions rebuild lazily,
# live vehicle locations repopulate within a minute or two as the
# AVL import commands keep polling.

docker exec bustimesorg-redis-1 redis-cli FLUSHALL
