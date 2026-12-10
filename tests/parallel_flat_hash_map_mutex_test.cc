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

#include <chrono>
#include <future>
#include <thread>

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

// ---------------------------------------------------------------------------
// Comparing or swapping a map with itself pairs each submap with itself, so
// both used to take the same submap mutex twice. These run on a helper thread
// so a regression fails here instead of hanging the whole test binary.
// ---------------------------------------------------------------------------
template <class F>
bool CompletesPromptly(F&& f) {
    std::promise<void> done;
    std::future<void> finished = done.get_future();
    std::thread worker([&]() { f(); done.set_value(); });
    if (finished.wait_for(std::chrono::seconds(30)) != std::future_status::ready) {
        worker.detach();
        return false;
    }
    worker.join();
    return true;
}

TEST(THIS_TEST_NAME, SelfComparisonDoesNotDeadlock) {
    // static, so a thread left stuck by a regression never sees the map go away
    static phmap::parallel_flat_hash_map_m<int, int> m;
    for (int i = 0; i < 128; ++i)
        m[i] = i;

    bool equal = false;
    ASSERT_TRUE(CompletesPromptly([&]() { equal = (m == m); }));
    EXPECT_TRUE(equal);
}

TEST(THIS_TEST_NAME, SelfSwapDoesNotDeadlock) {
    static phmap::parallel_flat_hash_map_m<int, int> m;
    for (int i = 0; i < 128; ++i)
        m[i] = i;

    ASSERT_TRUE(CompletesPromptly([&]() { m.swap(m); }));
    EXPECT_EQ(m.size(), size_t{128});
    EXPECT_EQ(m[42], 42);
}

}  // namespace
