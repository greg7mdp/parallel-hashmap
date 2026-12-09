#define THIS_HASH_MAP  parallel_flat_hash_map
#define THIS_TEST_NAME ParallelFlatHashMap

#if 1
    #define THIS_EXTRA_TPL_PARAMS , 4, std::mutex
#else
    #include <boost/thread/locks.hpp>
    #include <boost/thread/shared_mutex.hpp>
    #define THIS_EXTRA_TPL_PARAMS , 4, boost::upgrade_mutex
#endif

#define THIS_EXTRA_TPL_PARAMS_NULLMUTEX , 4, phmap::NullMutex

#include "parallel_hash_map_test.cc"

namespace {

// ---------------------------------------------------------------------------
// Minimal mutex recording what the lock wrappers do to it.
// ---------------------------------------------------------------------------
struct CountingMutex
{
    void lock()            { exclusive = true; }
    void unlock()          { exclusive = false; ++unlocks; }
    bool try_lock()        { if (exclusive) return false; exclusive = true; return true; }
    void lock_shared()     { shared = true; }
    void unlock_shared()   { shared = false; ++shared_unlocks; }
    bool try_lock_shared() { if (shared) return false; shared = true; return true; }

    bool exclusive      = false;
    bool shared         = false;
    int  unlocks        = 0;
    int  shared_unlocks = 0;
};

TEST(LockableBaseImpl, TryToLockTakesOwnership) {
    using Base = phmap::LockableBaseImpl<CountingMutex>;
    CountingMutex mtx;

    {
        Base::WriteLock lock(mtx, phmap::try_to_lock_t{});
        EXPECT_TRUE(mtx.exclusive);
        EXPECT_TRUE(lock.owns_lock());
    }
    EXPECT_FALSE(mtx.exclusive);
    EXPECT_EQ(mtx.unlocks, 1);

    {
        Base::ReadLock lock(mtx, phmap::try_to_lock_t{});
        EXPECT_TRUE(mtx.shared);
        EXPECT_TRUE(lock.owns_lock());
    }
    EXPECT_FALSE(mtx.shared);
    EXPECT_EQ(mtx.shared_unlocks, 1);
}

TEST(LockableBaseImpl, TryToLockReportsFailure) {
    using Base = phmap::LockableBaseImpl<CountingMutex>;
    CountingMutex mtx;
    mtx.exclusive = true;
    mtx.shared    = true;

    {
        Base::WriteLock lock(mtx, phmap::try_to_lock_t{});
        EXPECT_FALSE(lock.owns_lock());
    }
    {
        Base::ReadLock lock(mtx, phmap::try_to_lock_t{});
        EXPECT_FALSE(lock.owns_lock());
    }
    EXPECT_EQ(mtx.unlocks, 0);
    EXPECT_EQ(mtx.shared_unlocks, 0);
}

}  // namespace
