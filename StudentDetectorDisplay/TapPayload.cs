using System.Text.Json.Serialization;

namespace StudentDetectorDisplay;

public sealed class TapPayload
{
    [JsonPropertyName("epc")]
    public string? Epc { get; set; }

    [JsonPropertyName("student_id")]
    public string? StudentId { get; set; }

    [JsonPropertyName("student_name")]
    public string? StudentName { get; set; }

    [JsonPropertyName("enrolled")]
    public bool Enrolled { get; set; }

    [JsonPropertyName("sms_queued")]
    public bool SmsQueued { get; set; }

    [JsonPropertyName("sms_to")]
    public string? SmsTo { get; set; }

    [JsonPropertyName("student_grade")]
    public string? StudentGrade { get; set; }

    /// <summary>"student" | "teacher" | "staff" from enrollment (default student).</summary>
    [JsonPropertyName("person_role")]
    public string? PersonRole { get; set; }

    /// <summary>Optional HTTPS URL to show student photo in queue rows (reader can send later).</summary>
    [JsonPropertyName("photo_url")]
    public string? PhotoUrl { get; set; }

    /// <summary>"arrived" | "left" when use_arrived_left is true; null otherwise.</summary>
    [JsonPropertyName("event")]
    public string? Event { get; set; }
}
