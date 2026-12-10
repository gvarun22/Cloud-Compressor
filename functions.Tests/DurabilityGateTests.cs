using CloudCompressor;
using Xunit;

namespace CloudCompressor.Tests;

public class DurabilityGateTests
{
    private static readonly string ValidSha256 = new('a', 64);

    [Theory]
    [InlineData("sdr")]
    [InlineData("pq")]
    [InlineData("hlg")]
    public void CollectJobs_AcceptsValidValidationMetadata(string colorMode)
    {
        var metadata = new Dictionary<string, string>
        {
            ["validationversion"] = "1",
            ["colormode"] = colorMode,
            ["sha256"] = ValidSha256,
        };

        Assert.True(CollectJobs.TryParseValidationMetadata(metadata, out var mode, out var sha));
        Assert.Equal(colorMode, mode);
        Assert.Equal(ValidSha256, sha);
    }

    [Fact]
    public void CollectJobs_RejectsMissingOrMalformedValidationMetadata()
    {
        Assert.False(CollectJobs.TryParseValidationMetadata(
            new Dictionary<string, string>(), out _, out _));

        Assert.False(CollectJobs.TryParseValidationMetadata(
            new Dictionary<string, string>
            {
                ["validationversion"] = "2",
                ["colormode"] = "sdr",
                ["sha256"] = ValidSha256,
            }, out _, out _));

        Assert.False(CollectJobs.TryParseValidationMetadata(
            new Dictionary<string, string>
            {
                ["validationversion"] = "1",
                ["colormode"] = "dovi",
                ["sha256"] = ValidSha256,
            }, out _, out _));

        Assert.False(CollectJobs.TryParseValidationMetadata(
            new Dictionary<string, string>
            {
                ["validationversion"] = "1",
                ["colormode"] = "sdr",
                ["sha256"] = "not-a-valid-sha256",
            }, out _, out _));
    }

    [Theory]
    [InlineData(1000, 1000, true)]
    [InlineData(1000, 1200, true)]
    [InlineData(1000, 999, false)]
    [InlineData(0, 500, false)]
    public void CollectJobs_DiscardsNonSmallerOutputs(long originalSize, long outputSize, bool expectedDiscard)
    {
        Assert.Equal(expectedDiscard, CollectJobs.ShouldDiscardNoGain(originalSize, outputSize));
    }

    [Theory]
    [InlineData(true, 1, "sdr", 1000, 500, true)]
    [InlineData(true, 1, "pq", 1000, 500, true)]
    [InlineData(true, 1, "hlg", 1000, 500, true)]
    [InlineData(false, 1, "sdr", 1000, 500, false)]   // legacy iOS client without checksum check
    [InlineData(true, null, "sdr", 1000, 500, false)] // legacy unvalidated encode
    [InlineData(true, 1, "unknown", 1000, 500, false)]
    [InlineData(true, 1, "sdr", 1000, 1000, false)]   // not smaller
    [InlineData(true, 1, "sdr", 1000, 0, false)]      // empty output
    public void GetCompletedJobs_AuthorizesOriginalReplacementOnlyWhenAllGatesPass(
        bool validatesDownloads, int? validationVersion, string colorMode,
        long originalSize, long compressedSize, bool expected)
    {
        Assert.Equal(expected, GetCompletedJobs.CanReplaceOriginal(
            validatesDownloads, validationVersion, ValidSha256, colorMode, originalSize, compressedSize));
    }

    [Fact]
    public void GetCompletedJobs_BlocksReplacementWhenSha256Missing()
    {
        Assert.False(GetCompletedJobs.CanReplaceOriginal(true, 1, null, "sdr", 1000, 500));
        Assert.False(GetCompletedJobs.CanReplaceOriginal(true, 1, "", "sdr", 1000, 500));
    }

    [Theory]
    [InlineData("ready", true)]
    [InlineData("failed", true)]
    [InlineData("no_gain", true)]
    [InlineData("permanent_failure", true)]
    [InlineData("pending", false)]
    [InlineData("submitted", false)]
    [InlineData("processing", false)]
    [InlineData(null, false)]
    public void AcknowledgeJob_OnlyAllowsTerminalStatusTransitions(string? status, bool expected)
    {
        Assert.Equal(expected, AcknowledgeJob.CanAcknowledgeStatus(status));
    }

    [Theory]
    [InlineData("ready", "abc.mov", true)]
    [InlineData("ready", "", false)]
    [InlineData("failed", "abc.mov", false)]
    [InlineData("no_gain", "abc.mov", false)]
    [InlineData("permanent_failure", "abc.mov", false)]
    public void AcknowledgeJob_DeletesOutputBlobOnlyForReadyJobs(string status, string blobName, bool expected)
    {
        Assert.Equal(expected, AcknowledgeJob.ShouldDeleteOutputBlob(status, blobName));
    }

    [Fact]
    public void SyncProcessed_SelectRecentHashesGroupsOriginalAndCompressedByFilename()
    {
        var records = new[]
        {
            new ProcessedHashRecord("h1_orig", "2026-12-09T01:00:00Z", "IMG_001.MOV"),
            new ProcessedHashRecord("h1_comp", "2026-12-09T01:00:01Z", "IMG_001.MOV"),
            new ProcessedHashRecord("h2_orig", "2026-12-09T02:00:00Z", "IMG_002.MOV"),
            new ProcessedHashRecord("h2_comp", "2026-12-09T02:00:01Z", "IMG_002.MOV"),
            new ProcessedHashRecord("h3_only", "2026-12-09T03:00:00Z", ""),
        };

        var (thumbprints, videoKeys) = SyncProcessed.SelectRecentHashesToDelete(records, 2);

        Assert.Equal(new[] { "h3_only", "IMG_002.MOV" }, videoKeys);
        Assert.Equal(new[] { "h3_only", "h2_comp", "h2_orig" }, thumbprints);
    }

    [Theory]
    [InlineData("pending", true)]
    [InlineData("submitted", true)]
    [InlineData("processing", true)]
    [InlineData("ready", true)]
    [InlineData("retrieved", false)]
    [InlineData("failed", false)]
    [InlineData("no_gain", false)]
    [InlineData("permanent_failure", false)]
    [InlineData(null, false)]
    public void GetUploadUrl_IdentifiesActiveJobStatusesToPreventDuplicates(string? status, bool expected)
    {
        Assert.Equal(expected, GetUploadUrl.IsActiveJobStatus(status));
    }
}
