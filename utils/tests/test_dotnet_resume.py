import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dotnet_resume as d  # noqa: E402

SOURCE = """
namespace N.Tests;

[TestFixture(typeof(int))]
class PoolTests<T> : TestBase
{
    [Test, Explicit("Timing-based")]
    public async Task Slow([Values(1, 2)] int n)
    {
    }

    //[Test, Explicit]
    [Test]
    public void Fast() {}

    class Nested { public int Get() => 1; }

    [Explicit]
    [Test]
    public Task After_nested()
        => Task.CompletedTask;
}

[Explicit("Flakiness")]
public sealed class PhysicalTests
{
    [Test]
    public void Any() {}
}
"""


def test_explicit_tests(tmp_path):
    (tmp_path / "Tests.cs").write_text(SOURCE)
    classes, methods = d.explicit_tests(str(tmp_path))
    assert classes == {"PhysicalTests"}
    assert methods == {("PoolTests", "Slow"), ("PoolTests", "After_nested")}
    explicit = [d.is_explicit(t, classes, methods) for t in (
        "N.Tests.PoolTests<Int32>.Slow(1)", "N.Tests.PoolTests<Int32>.Fast",
        "N.Tests.PhysicalTests.Any", "N.Tests.OtherTests.Slow(1)")]
    assert explicit == [True, False, True, False]
