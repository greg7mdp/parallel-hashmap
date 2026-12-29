#include <cstdint>
#include <fstream>
#include <iterator>
#include <limits>
#include <parallel_hashmap/phmap.h>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "gtest/gtest.h"

#include "parallel_hashmap/phmap_dump.h"

namespace phmap {
namespace priv {
namespace {

TEST(DumpLoad, FlatHashSet_uint32) {
    phmap::flat_hash_set<uint32_t> st1 = { 1991, 1202 };

    {
        phmap::BinaryOutputArchive ar_out("./dump.data");
        EXPECT_TRUE(st1.phmap_dump(ar_out));
    }

    phmap::flat_hash_set<uint32_t> st2;
    {
        phmap::BinaryInputArchive ar_in("./dump.data");
        EXPECT_TRUE(st2.phmap_load(ar_in));
    }
    EXPECT_TRUE(st1 == st2);

    {
        std::stringstream ss;
        phmap::BinaryOutputArchive ar_out(ss);
        EXPECT_TRUE(st1.phmap_dump(ar_out));
        phmap::flat_hash_set<uint32_t> st3;
        phmap::BinaryInputArchive ar_in(ss);
        EXPECT_TRUE(st3.phmap_load(ar_in));
        EXPECT_TRUE(st1 == st3);
    }
}

TEST(DumpLoad, FlatHashMap_uint64_uint32) {
    phmap::flat_hash_map<uint64_t, uint32_t> mp1 = {
        { 78731, 99}, {13141, 299}, {2651, 101} };

    {
        phmap::BinaryOutputArchive ar_out("./dump.data");
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
    }

    phmap::flat_hash_map<uint64_t, uint32_t> mp2;
    {
        phmap::BinaryInputArchive ar_in("./dump.data");
        EXPECT_TRUE(mp2.phmap_load(ar_in));
    }

    {
        std::stringstream ss;
        phmap::BinaryOutputArchive ar_out(ss);
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
        phmap::flat_hash_map<uint64_t, uint32_t> mp3;
        phmap::BinaryInputArchive ar_in(ss);
        EXPECT_TRUE(mp3.phmap_load(ar_in));
        EXPECT_TRUE(mp1 == mp3);
    }

    EXPECT_TRUE(mp1 == mp2);
}

TEST(DumpLoad, ParallelFlatHashMap_uint64_uint32) {
    phmap::parallel_flat_hash_map<uint64_t, uint32_t> mp1 = {
        {99, 299}, {992, 2991}, {299, 1299} };

    {
        phmap::BinaryOutputArchive ar_out("./dump.data");
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
    }

    phmap::parallel_flat_hash_map<uint64_t, uint32_t> mp2;
    {
        phmap::BinaryInputArchive ar_in("./dump.data");
        EXPECT_TRUE(mp2.phmap_load(ar_in));
    }
    EXPECT_TRUE(mp1 == mp2);

    // test stringstream and dump/load in the middle of the stream
    {
        char hello[] = "Hello";
        std::stringstream ss;
        ss.write(hello, 5);
        phmap::BinaryOutputArchive ar_out(ss);
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
        phmap::parallel_flat_hash_map<uint64_t, uint32_t> mp3;
        phmap::BinaryInputArchive ar_in(ss);
        char s[5];
        ss.read(s, 5);
        for (int i = 0; i < 5; ++i) {
            EXPECT_EQ(hello[i], s[i]);
        }
        EXPECT_TRUE(mp3.phmap_load(ar_in));
        EXPECT_TRUE(mp1 == mp3);
    }
}

TEST(DumpLoad, MalformedArchiveIsRejected) {
    auto load = [](size_t size, size_t capacity) {
        std::string buf;
        auto put = [&](size_t v) { buf.append(reinterpret_cast<const char*>(&v), sizeof(v)); };
        put(s_version);
        put(size);
        put(capacity);
        std::string ctrl(capacity + Group::kWidth + 1, static_cast<char>(kEmpty));
        ctrl[0] = 0x01; // one full slot
        ctrl[capacity] = static_cast<char>(kSentinel);
        buf += ctrl;
        buf.append(sizeof(uint32_t) * capacity, '\0');
        // growth_left is only read once the header has been accepted
        bool header_ok = IsValidCapacity(capacity) && size <= CapacityToGrowth(capacity);
        put(header_ok ? CapacityToGrowth(capacity) - size : 0);

        std::stringstream ss(buf);
        phmap::BinaryInputArchive ar_in(ss);
        phmap::flat_hash_set<uint32_t> st;
        bool ok = st.phmap_load(ar_in);
        EXPECT_EQ(st.size(), ok ? size : 0u);
        return ok;
    };

    EXPECT_TRUE(load(1, 7));
    EXPECT_FALSE(load(1, 0));   // size without storage
    EXPECT_FALSE(load(1, 6));   // capacity not 2^n - 1
    EXPECT_FALSE(load(8, 7));   // size above max load
}

TEST(DumpLoad, CorruptCtrlAndGrowthLeftAreRejected) {
    // capacity 7, size 1: one full slot, the rest empty.
    auto load = [](const std::string& ctrl, size_t growth_left) {
        std::string buf;
        auto put = [&](size_t v) { buf.append(reinterpret_cast<const char*>(&v), sizeof(v)); };
        put(s_version);
        put(1); // size
        put(7); // capacity
        buf += ctrl;
        buf.append(sizeof(uint32_t) * 7, '\0');
        put(growth_left);

        std::stringstream ss(buf);
        phmap::BinaryInputArchive ar_in(ss);
        phmap::flat_hash_set<uint32_t> st;
        bool ok = st.phmap_load(ar_in);
        if (!ok) {
            EXPECT_EQ(st.size(), 0u);
            EXPECT_EQ(std::distance(st.begin(), st.end()), 0);
        }
        // whether the archive was accepted or rejected, the table must
        // stay usable: absent-key lookup terminates and insert works
        EXPECT_EQ(st.count(12345), 0u);
        st.insert(42);
        EXPECT_EQ(st.count(42), 1u);
        return ok;
    };
    auto valid_ctrl = []() {
        std::string ctrl(7 + Group::kWidth + 1, static_cast<char>(kEmpty));
        ctrl[0] = 0x01; // one full slot
        ctrl[7] = static_cast<char>(kSentinel);
        for (size_t i = 0; i < Group::kWidth; ++i)
            ctrl[7 + 1 + i] = ctrl[i]; // cloned bytes mirror the first slots
        return ctrl;
    };

    EXPECT_TRUE(load(valid_ctrl(), CapacityToGrowth(7) - 1));

    // a deleted slot is accounted for in growth_left
    {
        std::string ctrl = valid_ctrl();
        ctrl[1] = static_cast<char>(kDeleted);
        ctrl[7 + 1 + 1] = ctrl[1];
        EXPECT_TRUE(load(ctrl, CapacityToGrowth(7) - 2));
        EXPECT_FALSE(load(ctrl, CapacityToGrowth(7) - 1));
    }

    // every slot full although size is 1: lookup of an absent key would
    // never find an empty slot and loop forever
    {
        std::string ctrl(7 + Group::kWidth + 1, '\x01');
        ctrl[7] = static_cast<char>(kSentinel);
        EXPECT_FALSE(load(ctrl, CapacityToGrowth(7) - 1));
    }
    // a corrupt sentinel or cloned bytes are rebuilt from the ctrl bytes
    // of the slots themselves, so the archive still loads and works
    {
        std::string ctrl = valid_ctrl();
        ctrl[7] = static_cast<char>(kEmpty);
        ctrl[7 + 1] = static_cast<char>(kEmpty);
        EXPECT_TRUE(load(ctrl, CapacityToGrowth(7) - 1));
    }
    // a ctrl byte that is neither full, empty nor deleted
    {
        std::string ctrl = valid_ctrl();
        ctrl[1] = static_cast<char>(-3);
        ctrl[7 + 1 + 1] = ctrl[1];
        EXPECT_FALSE(load(ctrl, CapacityToGrowth(7) - 1));
    }
    // growth_left that would let inserts fill the table past its capacity
    EXPECT_FALSE(load(valid_ctrl(), std::numeric_limits<size_t>::max()));
    EXPECT_FALSE(load(valid_ctrl(), CapacityToGrowth(7)));
}

TEST(DumpLoad, HugeCapacityIsRejected) {
    // capacity = SIZE_MAX passes IsValidCapacity() but initialize_slots()
    // rejects it with std::length_error. phmap_load() must roll back the
    // header fields, so the table stays empty and destructible afterwards.
    std::string buf;
    auto put = [&](size_t v) { buf.append(reinterpret_cast<const char*>(&v), sizeof(v)); };
    put(s_version);
    put(0); // size
    put(std::numeric_limits<size_t>::max()); // capacity

    std::stringstream ss(buf);
    phmap::BinaryInputArchive ar_in(ss);
    phmap::flat_hash_set<uint32_t> st;

    EXPECT_THROW(st.phmap_load(ar_in), std::length_error);
    EXPECT_TRUE(st.empty());
    EXPECT_EQ(st.size(), 0u);
    st.insert(42);
    EXPECT_EQ(st.size(), 1u);
    EXPECT_EQ(st.count(42), 1u);
}

TEST(DumpLoad, TruncatedArchiveIsRejected) {
    phmap::flat_hash_map<uint64_t, uint64_t> mp1;
    for (uint64_t i = 0; i < 100; ++i)
        mp1[i] = i * 1000 + 7;

    std::stringstream out;
    {
        phmap::BinaryOutputArchive ar_out(out);
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
    }
    const std::string full = out.str();

    // every prefix of a valid archive is short, and must be reported as such
    for (size_t len : { size_t(0), size_t(8), 3 * sizeof(size_t), full.size() / 2,
                        full.size() - 1 }) {
        std::stringstream in(full.substr(0, len));
        phmap::BinaryInputArchive ar_in(in);
        phmap::flat_hash_map<uint64_t, uint64_t> mp2;
        EXPECT_FALSE(mp2.phmap_load(ar_in)) << "prefix of " << len << " bytes";
        EXPECT_EQ(mp2.size(), 0u);
        EXPECT_EQ(std::distance(mp2.begin(), mp2.end()), 0);
    }

    std::stringstream in(full);
    phmap::BinaryInputArchive ar_in(in);
    phmap::flat_hash_map<uint64_t, uint64_t> mp3;
    EXPECT_TRUE(mp3.phmap_load(ar_in));
    EXPECT_TRUE(mp1 == mp3);
}

TEST(DumpLoad, TruncatedParallelArchiveIsRejected) {
    phmap::parallel_flat_hash_map<uint64_t, uint32_t> mp1;
    for (uint64_t i = 0; i < 100; ++i)
        mp1[i] = static_cast<uint32_t>(i);

    std::stringstream out;
    {
        phmap::BinaryOutputArchive ar_out(out);
        EXPECT_TRUE(mp1.phmap_dump(ar_out));
    }
    const std::string full = out.str();

    std::stringstream in(full.substr(0, full.size() / 2));
    phmap::BinaryInputArchive ar_in(in);
    phmap::parallel_flat_hash_map<uint64_t, uint32_t> mp2;
    EXPECT_FALSE(mp2.phmap_load(ar_in));
}

TEST(DumpLoad, DumpToUnwritableStreamFails) {
    phmap::flat_hash_set<uint32_t> st = { 1991, 1202 };
    phmap::BinaryOutputArchive ar_out("./no_such_directory/dump.data");
    EXPECT_FALSE(st.phmap_dump(ar_out));
}

// an archive shaped like cereal's, whose saveBinary/loadBinary return void
class VoidReturningArchive {
public:
    explicit VoidReturningArchive(std::stringstream& ss) : ss_(ss) {}

    void saveBinary(const void* p, size_t sz) {
        ss_.write(reinterpret_cast<const char*>(p), (std::streamsize)sz);
    }

    void loadBinary(void* p, size_t sz) {
        ss_.read(reinterpret_cast<char*>(p), (std::streamsize)sz);
    }

private:
    std::stringstream& ss_;
};

// an archive which does not report success still compiles, and phmap_dump /
// phmap_load behave as they always did with it
TEST(DumpLoad, ArchiveWithoutReturnValues) {
    phmap::flat_hash_map<uint64_t, uint64_t> mp1;
    for (uint64_t i = 0; i < 100; ++i)
        mp1[i] = i * 1000 + 7;

    std::stringstream ss;
    VoidReturningArchive ar(ss);
    EXPECT_TRUE(mp1.phmap_dump(ar));

    phmap::flat_hash_map<uint64_t, uint64_t> mp2;
    EXPECT_TRUE(mp2.phmap_load(ar));
    EXPECT_TRUE(mp1 == mp2);
}

}
}
}

