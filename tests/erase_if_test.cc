#include <vector>

#include "gtest/gtest.h"

#include "parallel_hashmap/btree.h"
#include "parallel_hashmap/phmap.h"

namespace phmap {
namespace priv {
namespace {

TEST(EraseIf, FlatHashSet_uint32) {
    phmap::flat_hash_set<uint32_t> st1 = { 3, 6, 7, 9 };
    auto num_erased = erase_if(st1, [](const uint32_t& v) { return v >= 7; });
    EXPECT_TRUE(num_erased == 2);

    phmap::flat_hash_set<uint32_t> st2 = { 0, 2, 3, 6 };
    num_erased = erase_if(st2, [](const uint32_t& v) { return v <= 2; });
    EXPECT_TRUE(num_erased == 2);

    EXPECT_TRUE(st1 == st2);
}

TEST(EraseIf, FlatHashMap_uint64_uint32) {
    using map = phmap::flat_hash_map<uint32_t, uint32_t>;
    map st1 = { {3, 0}, {6, 0}, {7, 0}, {9, 0} };
    auto num_erased = erase_if(st1, [](const map::value_type& v) { return v.first >= 7; });
    EXPECT_TRUE(num_erased == 2);

    map st2 = { {0, 0}, {2, 0}, {3, 0}, {6, 0} };
    num_erased = erase_if(st2, [](const map::value_type& v) { return v.first <= 2; });
    EXPECT_TRUE(num_erased == 2);

    EXPECT_TRUE(st1 == st2);
}

TEST(EraseIf, ParallelFlatHashMap_uint64_uint32) {
    using map = phmap::parallel_flat_hash_map<uint32_t, uint32_t>;
    map st1 = { {3, 0}, {6, 0}, {7, 0}, {9, 0} };
    auto num_erased = erase_if(st1, [](const map::value_type& v) { return v.first >= 7; });
    EXPECT_TRUE(num_erased == 2);

    map st2 = { {0, 0}, {2, 0}, {3, 0}, {6, 0} };
    num_erased = erase_if(st2, [](const map::value_type& v) { return v.first <= 2; });
    EXPECT_TRUE(num_erased == 2);

    EXPECT_TRUE(st1 == st2);
}

}

TEST(EraseIf, BtreeContainersReturnCount) {
    auto even = [](int v) { return v % 2 == 0; };
    auto even_key = [](const std::pair<const int, int>& v) { return v.first % 2 == 0; };

    phmap::btree_set<int> set = { 1, 2, 3, 4 };
    EXPECT_EQ(erase_if(set, even), 2u);
    EXPECT_EQ(set.size(), 2u);

    phmap::btree_multiset<int> mset = { 1, 2, 2, 3 };
    EXPECT_EQ(erase_if(mset, even), 2u);
    EXPECT_EQ(mset.size(), 2u);

    phmap::btree_map<int, int> map = { {1, 0}, {2, 0}, {3, 0} };
    EXPECT_EQ(erase_if(map, even_key), 1u);
    EXPECT_EQ(map.size(), 2u);

    phmap::btree_multimap<int, int> mmap = { {2, 0}, {2, 1}, {3, 0} };
    EXPECT_EQ(erase_if(mmap, even_key), 2u);
    EXPECT_EQ(mmap.size(), 1u);
}

}
}

