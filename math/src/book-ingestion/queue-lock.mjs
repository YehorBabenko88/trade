import {DatabaseSync} from 'node:sqlite';
import {lstatSync} from 'node:fs';
import {join} from 'node:path';
import {assert} from './queue-contract.mjs';
// Kept in its own module: the lock database is not the queue store, and the
// Q01 fault lab instruments the queue's own node:sqlite import (constructor,
// BEGIN, COMMIT barriers) to inject faults into queue.sqlite only.
// Cross-process queue lock. A writer's COMMIT creates and unlinks the rollback
// journal; a concurrent opener's checkFiles could observe two detached
// journals in a row (measured on a busy store) and fail closed although the
// store is valid. Every storage check and every COMMIT/ROLLBACK (the only
// points where the queue's rollback journal is unlinked) runs under one
// exclusive lock on a separate, always-empty SQLite file, so a check never
// overlaps another writer's journal removal. The lock is held only for those
// short steps, never across a whole transaction. The journal guards are unchanged.
const LOCK_FILE='queue.lock';
function lockQueue(directory){
 const file=join(directory,LOCK_FILE);
 try{const s=lstatSync(file);assert(s.isFile()&&!s.isSymbolicLink()&&s.nlink===1&&s.size===0,'Unsafe queue storage');}catch(e){if(e.code!=='ENOENT')throw e;}
 const lock=new DatabaseSync(file);
 // MEMORY journal and no writes: the lock file stays empty and never gets a journal.
 try{lock.exec('PRAGMA busy_timeout=5000; PRAGMA journal_mode=MEMORY; BEGIN EXCLUSIVE');}catch(e){lock.close();throw e;}
 return lock;
}
function unlockQueue(lock){try{lock.exec('ROLLBACK')}catch{}lock.close();}
export function underQueueLock(directory,fn){const lock=lockQueue(directory);try{return fn();}finally{unlockQueue(lock);}}
