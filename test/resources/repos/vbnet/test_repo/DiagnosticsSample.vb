Imports System

Namespace TestProject
    Public Module DiagnosticsSample
        Public Function BrokenFactory() As String
            Return missingGreeting
        End Function

        Public Sub BrokenConsumer()
            Dim value As String = BrokenFactory()
            Console.WriteLine(value)
            Console.WriteLine(missingConsumerValue)
        End Sub
    End Module
End Namespace
