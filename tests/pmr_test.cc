// ---------------------------------------------------------------------------
// Tests for the phmap containers used with std::pmr::polymorphic_allocator
// (phmap::pmr:: aliases). polymorphic_allocator is stateful and does not
// propagate on copy/move assignment or swap, so it exercises the allocator
// aware paths of the containers.
// ---------------------------------------------------------------------------
#include "parallel_hashmap/btree.h"
#include "parallel_hashmap/phmap.h"

#include "gtest/gtest.h"

#if PHMAP_HAVE_PMR

    #include <map>
    #include <memory_resource>
    #include <mutex>
    #include <string>

namespace {

// memory resource keeping track of the bytes allocated through it
class counting_resource : public std::pmr::memory_resource {
public:
    size_t live  = 0; // bytes currently allocated
    size_t total = 0; // bytes allocated so far

    ~counting_resource() override { EXPECT_EQ(live, 0u) << "memory leaked from resource"; }

private:
    void* do_allocate(size_t bytes, size_t align) override {
        live += bytes;
        total += bytes;
        return std::pmr::new_delete_resource()->allocate(bytes, align);
    }
    void do_deallocate(void* p, size_t bytes, size_t align) override {
        live -= bytes;
        std::pmr::new_delete_resource()->deallocate(p, bytes, align);
    }
    bool do_is_equal(const std::pmr::memory_resource& o) const noexcept override { return this == &o; }
};

using str = std::pmr::string;

// long enough to defeat the small string optimization, so that the strings
// allocate from their resource.
str make_str(int i, std::pmr::memory_resource* r = std::pmr::get_default_resource()) {
    return str(std::string(40, char('a' + i % 26)) + std::to_string(i), r);
}

constexpr int num_items = 1000;

// ----------------------------------------------------------------------------
// typed tests for the maps
// ----------------------------------------------------------------------------
template<class M>
class PmrMapTest : public ::testing::Test {
protected:
    using A = typename M::allocator_type;

    // any allocation the containers make with a default constructed
    // polymorphic_allocator ends up here
    counting_resource                 dflt;
    std::pmr::memory_resource* const  prev = std::pmr::set_default_resource(&dflt);
    counting_resource                 r1, r2;

    ~PmrMapTest() override { std::pmr::set_default_resource(prev); }

    static M make(std::pmr::memory_resource* r) { return M(A(r)); }

    static void fill(M& m) {
        for (int i = 0; i < num_items; ++i)
            m.emplace(make_str(i, m.get_allocator().resource()), make_str(i + 1, m.get_allocator().resource()));
    }

    static std::map<std::string, std::string> contents(const M& m) {
        std::map<std::string, std::string> res;
        for (const auto& [k, v] : m)
            res.emplace(std::string(k), std::string(v));
        return res;
    }

    // the container and all its elements use resource `r` (uses-allocator
    // construction propagates the container's allocator to the elements)
    static bool uses(const M& m, std::pmr::memory_resource* r) {
        if (m.get_allocator().resource() != r)
            return false;
        for (const auto& [k, v] : m)
            if (k.get_allocator().resource() != r || v.get_allocator().resource() != r)
                return false;
        return true;
    }
};

using MapTypes = ::testing::Types<phmap::pmr::flat_hash_map<str, str>,
                                  phmap::pmr::node_hash_map<str, str>,
                                  phmap::pmr::parallel_flat_hash_map<str, str>,
                                  phmap::pmr::parallel_node_hash_map<str, str>,
                                  phmap::pmr::parallel_flat_hash_map<str, str, phmap::Hash<str>, std::equal_to<str>, 4, std::mutex>,
                                  phmap::pmr::btree_map<str, str>,
                                  phmap::pmr::btree_multimap<str, str>>;
TYPED_TEST_SUITE(PmrMapTest, MapTypes);

TYPED_TEST(PmrMapTest, AllocatesFromResource) {
    {
        auto m = this->make(&this->r1);
        this->fill(m);
        EXPECT_EQ(m.size(), size_t(num_items));
        EXPECT_TRUE(this->uses(m, &this->r1));
        EXPECT_GT(this->r1.live, 0u);
    }
    EXPECT_EQ(this->r1.live, 0u);
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, CopyUsesDefaultResource) {
    // select_on_container_copy_construction returns a polymorphic_allocator
    // using the default resource
    auto m = this->make(&this->r1);
    this->fill(m);
    TypeParam c(m);
    EXPECT_TRUE(this->uses(c, &this->dflt));
    EXPECT_EQ(this->contents(c), this->contents(m));
}

TYPED_TEST(PmrMapTest, AllocatorExtendedCopy) {
    auto m = this->make(&this->r1);
    this->fill(m);
    TypeParam c(m, &this->r2);
    EXPECT_TRUE(this->uses(c, &this->r2));
    EXPECT_EQ(this->contents(c), this->contents(m));
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, MoveKeepsResourceWithoutAllocating) {
    auto m = this->make(&this->r1);
    this->fill(m);
    const auto expected = this->contents(m);
    const auto total    = this->r1.total;
    TypeParam  m2(std::move(m));
    EXPECT_EQ(this->r1.total, total); // memory taken over, nothing reallocated
    EXPECT_TRUE(this->uses(m2, &this->r1));
    EXPECT_EQ(this->contents(m2), expected);
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, AllocatorExtendedMoveSameResource) {
    auto m = this->make(&this->r1);
    this->fill(m);
    const auto expected = this->contents(m);
    const auto total    = this->r1.total;
    TypeParam  m2(std::move(m), &this->r1);
    EXPECT_EQ(this->r1.total, total);
    EXPECT_TRUE(this->uses(m2, &this->r1));
    EXPECT_EQ(this->contents(m2), expected);
}

TYPED_TEST(PmrMapTest, AllocatorExtendedMoveOtherResource) {
    auto m = this->make(&this->r1);
    this->fill(m);
    const auto expected = this->contents(m);
    TypeParam  m2(std::move(m), &this->r2);
    EXPECT_TRUE(this->uses(m2, &this->r2));
    EXPECT_EQ(this->contents(m2), expected);
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, MoveAssignSameResource) {
    auto m = this->make(&this->r1);
    this->fill(m);
    const auto expected = this->contents(m);
    auto       d        = this->make(&this->r1);
    const auto total    = this->r1.total;
    d                   = std::move(m);
    EXPECT_EQ(this->r1.total, total);
    EXPECT_TRUE(this->uses(d, &this->r1));
    EXPECT_EQ(this->contents(d), expected);
}

TYPED_TEST(PmrMapTest, MoveAssignOtherResource) {
    // the allocator does not propagate: the elements are moved into r2
    auto m = this->make(&this->r1);
    this->fill(m);
    const auto expected = this->contents(m);
    auto       d        = this->make(&this->r2);
    d                   = std::move(m);
    EXPECT_TRUE(this->uses(d, &this->r2));
    EXPECT_EQ(this->contents(d), expected);
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, CopyAssignKeepsResource) {
    auto m = this->make(&this->r1);
    this->fill(m);
    auto d = this->make(&this->r2);
    d.emplace(make_str(-1, &this->r2), make_str(-2, &this->r2));
    d = m;
    EXPECT_TRUE(this->uses(d, &this->r2));
    EXPECT_EQ(this->contents(d), this->contents(m));
    EXPECT_EQ(this->dflt.total, 0u);
}

TYPED_TEST(PmrMapTest, SwapSameResource) {
    auto a = this->make(&this->r1);
    this->fill(a);
    auto b = this->make(&this->r1);
    b.emplace(make_str(-1), make_str(-2));
    const auto ca = this->contents(a), cb = this->contents(b);
    a.swap(b);
    EXPECT_EQ(this->contents(a), cb);
    EXPECT_EQ(this->contents(b), ca);
    EXPECT_TRUE(this->uses(a, &this->r1));
    EXPECT_TRUE(this->uses(b, &this->r1));
}

// ----------------------------------------------------------------------------
// sets
// ----------------------------------------------------------------------------
template<class S>
void test_set() {
    using A = typename S::allocator_type;
    counting_resource r1, r2;
    {
        S s{ A(&r1) };
        for (int i = 0; i < num_items; ++i)
            s.insert(make_str(i));
        EXPECT_GT(r1.live, 0u);
        for (const auto& k : s)
            EXPECT_EQ(k.get_allocator().resource(), &r1);

        S c(s, A(&r2));
        EXPECT_EQ(c.get_allocator().resource(), &r2);
        EXPECT_EQ(c.size(), s.size());

        const auto total = r1.total;
        S          m(std::move(s));
        EXPECT_EQ(r1.total, total);
        EXPECT_EQ(m.get_allocator().resource(), &r1);
        EXPECT_EQ(m.size(), size_t(num_items));

        S d{ A(&r2) };
        d = std::move(m);
        EXPECT_EQ(d.get_allocator().resource(), &r2);
        EXPECT_EQ(d.size(), size_t(num_items));
        for (const auto& k : d)
            EXPECT_EQ(k.get_allocator().resource(), &r2);
    }
}

TEST(PmrSetTest, FlatHashSet) { test_set<phmap::pmr::flat_hash_set<str>>(); }
TEST(PmrSetTest, NodeHashSet) { test_set<phmap::pmr::node_hash_set<str>>(); }
TEST(PmrSetTest, ParallelFlatHashSet) { test_set<phmap::pmr::parallel_flat_hash_set<str>>(); }
TEST(PmrSetTest, ParallelNodeHashSet) { test_set<phmap::pmr::parallel_node_hash_set<str>>(); }
TEST(PmrSetTest, BtreeSet) { test_set<phmap::pmr::btree_set<str>>(); }
TEST(PmrSetTest, BtreeMultiset) { test_set<phmap::pmr::btree_multiset<str>>(); }

TEST(PmrSetTest, BtreeRangeAndInitListConstructors) {
    using S = phmap::pmr::btree_set<int>;
    using M = phmap::pmr::btree_multiset<int>;
    counting_resource r;
    const int         v[] = { 3, 1, 2, 3 };
    {
        S s1(std::begin(v), std::end(v), S::allocator_type(&r));
        S s2({ 3, 1, 2, 3 }, S::allocator_type(&r));
        M m1(std::begin(v), std::end(v), M::allocator_type(&r));
        M m2({ 3, 1, 2, 3 }, M::allocator_type(&r));
        EXPECT_EQ(s1.size(), 3u);
        EXPECT_EQ(s2.size(), 3u);
        EXPECT_EQ(m1.size(), 4u);
        EXPECT_EQ(m2.size(), 4u);
        EXPECT_EQ(s1.get_allocator().resource(), &r);
        EXPECT_EQ(m2.get_allocator().resource(), &r);
        EXPECT_GT(r.live, 0u);
    }
}

} // namespace

#endif // PHMAP_HAVE_PMR
