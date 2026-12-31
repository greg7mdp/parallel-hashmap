// ---------------------------------------------------------------------------
// Checks that the phmap headers compile, and basically work, with the C++
// standard the project is configured with (CMAKE_CXX_STANDARD, e.g. C++11).
//
// The other tests link with googletest, which requires C++17 and propagates
// that requirement to them, so this test intentionally does not use it.
// ---------------------------------------------------------------------------
#include "parallel_hashmap/btree.h"
#include "parallel_hashmap/phmap.h"
#include "parallel_hashmap/phmap_dump.h"
#include "parallel_hashmap/phmap_utils.h"

#include <cstdio>
#include <mutex>
#include <string>
#include <utility>

static int g_failures = 0;

#define CHECK(cond)                                                          \
    do {                                                                     \
        if (!(cond)) {                                                       \
            std::fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__,      \
                         __LINE__, #cond);                                   \
            ++g_failures;                                                    \
        }                                                                    \
    } while (false)

struct Point {
    int x, y;
    bool operator==(const Point& o) const { return x == o.x && y == o.y; }
    friend size_t hash_value(const Point& p) { return phmap::HashState().combine(0, p.x, p.y); }
};

template <class Set>
static void check_set() {
    Set s;
    for (int i = 0; i < 100; ++i) s.insert(i);
    s.insert(5);
    CHECK(s.size() == 100);
    CHECK(s.count(42) == 1);
    CHECK(s.erase(42) == 1);
    CHECK(s.find(42) == s.end());
    Set c(s);
    CHECK(c == s);
    Set m(std::move(c));
    CHECK(m.size() == 99);
}

template <class Map>
static void check_map() {
    Map m;
    for (int i = 0; i < 100; ++i) m[i] = std::to_string(i);
    m.emplace(1, "dup");
    m.insert(std::make_pair(200, std::string("200")));
    CHECK(m.size() == 101);
    CHECK(m.at(7) == "7");
    CHECK(m.erase(7) == 1);
    CHECK(m.count(7) == 0);
    Map c(m);
    CHECK(c == m);
    Map d;
    d = std::move(c);
    CHECK(d.size() == 100);
}

template <class Map>
static void check_multimap() {
    Map m;
    for (int i = 0; i < 100; ++i) m.insert(std::make_pair(i % 10, std::to_string(i)));
    CHECK(m.size() == 100);
    CHECK(m.count(3) == 10);
}

static void check_dump() {
    phmap::flat_hash_map<unsigned, int> m;
    for (unsigned i = 0; i < 1000; ++i) m[i] = int(i) * 2;
    const char* file = "headers_test_dump.bin";
    {
        phmap::BinaryOutputArchive ar(file);
        CHECK(m.phmap_dump(ar));
    }
    phmap::flat_hash_map<unsigned, int> l;
    {
        phmap::BinaryInputArchive ar(file);
        CHECK(l.phmap_load(ar));
    }
    CHECK(l == m);
    std::remove(file);
}

int main() {
    check_set<phmap::flat_hash_set<int>>();
    check_set<phmap::node_hash_set<int>>();
    check_set<phmap::parallel_flat_hash_set<int>>();
    check_set<phmap::parallel_node_hash_set<int>>();
    check_set<phmap::btree_set<int>>();

    check_map<phmap::flat_hash_map<int, std::string>>();
    check_map<phmap::node_hash_map<int, std::string>>();
    check_map<phmap::parallel_flat_hash_map<int, std::string>>();
    check_map<phmap::parallel_node_hash_map<int, std::string>>();
    check_map<phmap::parallel_flat_hash_map_m<int, std::string>>();   // with std::mutex
    check_map<phmap::btree_map<int, std::string>>();

    check_multimap<phmap::btree_multimap<int, std::string>>();
    {
        phmap::btree_multiset<int> s;
        for (int i = 0; i < 100; ++i) s.insert(i % 10);
        CHECK(s.count(3) == 10);
    }

    // user type hashed through hash_value / phmap::HashState
    {
        phmap::flat_hash_set<Point> s;
        s.insert(Point{1, 2});
        s.insert(Point{1, 2});
        s.insert(Point{2, 1});
        CHECK(s.size() == 2);
    }

    // parallel map extended APIs
    {
        phmap::parallel_flat_hash_map_m<int, int> m;
        m.try_emplace_l(1, [](std::pair<const int, int>& v) { ++v.second; }, 10);
        m.try_emplace_l(1, [](std::pair<const int, int>& v) { ++v.second; }, 10);
        int val = 0;
        CHECK(m.if_contains(1, [&](const std::pair<const int, int>& v) { val = v.second; }));
        CHECK(val == 11);
    }

    check_dump();

#if PHMAP_HAVE_PMR
    {
        std::pmr::monotonic_buffer_resource r;
        phmap::pmr::flat_hash_map<int, int> m(&r);
        phmap::pmr::btree_set<int> s(&r);
        for (int i = 0; i < 100; ++i) { m[i] = i; s.insert(i); }
        CHECK(m.size() == 100 && s.size() == 100);
        CHECK(m.get_allocator().resource() == &r);
    }
#endif

    if (g_failures)
        std::fprintf(stderr, "%d check(s) failed\n", g_failures);
    else
        std::printf("all checks passed (__cplusplus = %ld)\n", long(__cplusplus));
    return g_failures ? 1 : 0;
}
